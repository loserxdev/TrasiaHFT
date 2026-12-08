"""趋势结构策略（核心主观策略的程序化版本）

核心依据（全部可客观计算，见 hlq/structure.py）：
  ① 日 K 线多空：日线波段结构（高低点同时抬高 = 多头，同时降低 = 空头）
  ② 长周期最高点 / 最低点：过去 N 日（默认 250 ≈ 1 年）区间及当前位置
  ③ 趋势线：多头用两个抬高的日线波段低点连线，空头用两个降低的日线波段高点连线
  ④ 超买 / 超卖：k 根标准化收益在该品种自身历史分布中的百分位（不是 RSI 30/70 固定阈值）

两类入场：
  A. 顺势回调（主力）：
     多：日线多头 + 日线收盘仍在上升趋势线之上 + 价格回到趋势线/最近日线波段低点附近（≤ near_line_atr × 日 ATR）
         + 日内超卖（百分位 ≤ os_pct）+ 反转确认（本根收盘 > 上一根最高价）
     空：完全镜像（日线空头 + 下降趋势线附近 + 日内超买 + 本根收盘 < 上一根最低价）
  B. 长周期极值反转：
     多：价格处于长周期区间底部（pos ≤ extreme_zone）+ 日线超卖（百分位 ≤ daily_os_pct，近 lookback 日内出现过）
         + 结构转强（最新日线波段低点高于长周期最低点 = 出现更高低点，或日线收盘突破下降趋势线）+ 反转确认
     空：镜像（长周期顶部 + 日线超买 + 出现更低高点或跌破上升趋势线）

止损（结构性，天然较宽）：
  A：min(上升趋势线当前值, 最近日线波段低点) − stop_buffer_atr × 日 ATR
  B：长周期最低点 − stop_buffer_atr × 日 ATR
止盈（让利润奔跑）：
  不设近端固定止盈（tp_r 为空）；浮盈达到 trail_after_r × 初始风险后，
  止损跟随最近确认的日内波段低点（多）/高点（空）上移（StopUpdate），只朝有利方向移动。
离场：
  A：日线多空翻转，或日线收盘有效跌破趋势线（多）/ 突破趋势线（空）
  B：止损或结构移动止损
"""
from __future__ import annotations

from ..market import Candle
from ..structure import (atr_last, find_pivots, long_cycle_range, obos_percentile, regime,
                         resample_daily, trendline)
from ..types import ExitSignal, ManagedPosition, Signal, StopUpdate
from .base import Strategy

DAY_MS = 86_400_000


class TrendStructure(Strategy):
    type = "trend_structure"

    def __init__(self, name: str, cfg: dict):
        super().__init__(name, cfg)
        p = self.params
        self.daily_k = int(p.get("daily_pivot_k", 3))
        self.intra_k = int(p.get("intraday_pivot_k", 3))
        self.cycle_days = int(p.get("long_cycle_days", 250))
        self.min_days = int(p.get("min_daily_bars", 60))
        self.obos_k = int(p.get("obos_k", 6))
        self.obos_win = int(p.get("obos_window", 120))
        self.os_pct = float(p.get("os_pct", 0.10))
        self.ob_pct = float(p.get("ob_pct", 0.90))
        self.d_obos_k = int(p.get("daily_obos_k", 5))
        self.d_obos_win = int(p.get("daily_obos_window", 120))
        self.d_os_pct = float(p.get("daily_os_pct", 0.05))
        self.d_ob_pct = float(p.get("daily_ob_pct", 0.95))
        self.d_obos_lookback = int(p.get("daily_obos_lookback", 5))
        self.near_atr = float(p.get("near_line_atr", 1.0))
        self.buf_atr = float(p.get("stop_buffer_atr", 0.5))
        self.trail_buf_atr = float(p.get("trail_buffer_atr", 0.25))
        self.extreme_zone = float(p.get("extreme_zone", 0.15))
        self.trail_after_r = float(p.get("trail_after_r", 1.0))
        self.tp_r = p.get("tp_r")               # None = 让利润奔跑
        self.setups = set(p.get("setups", ["pullback", "reversal"]))
        # 只做顺势：信号方向必须与日线多空一致（2026-12-08 诊断：逆势/震荡中的反转单 60 笔 −6.7R，顺势 15 笔 +3.2R）
        self.trend_only = bool(p.get("trend_only", True))
        # 提前保本：浮盈 ≥ breakeven_r × 初始风险 → 止损移到保本价（诊断：9/32 止损单曾浮盈 >6% 后回落吃满 −1R）
        self.breakeven_r = p.get("breakeven_r")   # 默认关闭：回测显示提前保本提高胜率但降低期望（截断了趋势单）
        self.breakeven_buffer_pct = float(p.get("breakeven_buffer_pct", 0.1))   # 保本价外加 0.1% 覆盖手续费
        self.max_hold_ms = int(p["max_hold_days"] * DAY_MS) if p.get("max_hold_days") else None

    # ---------- 窗口 ----------
    @property
    def bars_per_day(self) -> int:
        return max(1, DAY_MS // self.bar_ms)

    def warmup_bars(self) -> int:
        return self.min_days * self.bars_per_day

    def lookback_bars(self) -> int:
        """回测/引擎传入的 K 线窗口长度（需覆盖长周期区间）。"""
        return (self.cycle_days + 10) * self.bars_per_day

    # ---------- 日线上下文 ----------
    def _daily(self, candles: list[Candle], now_ms: int) -> list[Candle]:
        if self.bar_ms >= DAY_MS:
            return list(candles)
        d = resample_daily(candles)
        # 最后一天未走完则剔除（只用已收盘日线判定结构）
        if d and (now_ms // DAY_MS) * DAY_MS <= d[-1].t:
            d = d[:-1]
        return d

    def _context(self, candles: list[Candle], now_ms: int) -> dict | None:
        """日线上下文只依赖"已收盘日线"，同一天内不变 → 按 (品种, 当前UTC日) 缓存，避免每根 K 线重算。
        注意：止损管理需要的日内数据（当前价、日内波段点）不在缓存内，每根 K 线照常计算。"""
        cache = self.__dict__.setdefault("_ctx_cache", {})
        coin = getattr(self, "_cur_coin", "")
        day = now_ms // DAY_MS
        ent = cache.get(coin)
        if ent is not None and ent[0] == day:
            return ent[1]
        ctx = self._context_uncached(candles, now_ms)
        cache[coin] = (day, ctx)
        return ctx

    def _context_uncached(self, candles: list[Candle], now_ms: int) -> dict | None:
        daily = self._daily(candles, now_ms)
        if len(daily) < self.min_days:
            return None
        piv = find_pivots(daily, self.daily_k)
        datr = atr_last(daily, 14)
        if not datr or datr <= 0:
            return None
        lo, hi, pos = long_cycle_range(daily, self.cycle_days)
        n = len(daily)
        up = trendline(piv, "up")
        dn = trendline(piv, "down")
        dcloses = [c.c for c in daily]
        d_obos_hist = []
        for j in range(max(0, self.d_obos_lookback - 1), -1, -1):
            sub = dcloses[: n - j] if j else dcloses
            v = obos_percentile(sub, self.d_obos_k, min(self.d_obos_win, max(20, len(sub) - self.d_obos_k - 3)))
            if v is not None:
                d_obos_hist.append(v)
        return {
            "daily": daily, "piv": piv, "regime": regime(piv), "datr": datr,
            "lo": lo, "hi": hi, "pos": pos, "n": n,
            "up": up, "dn": dn,
            "up_now": up.value_at(n) if up else None,      # 外推到"今天"
            "dn_now": dn.value_at(n) if dn else None,
            "last_low": next((p for p in reversed(piv) if p.kind == "L"), None),
            "last_high": next((p for p in reversed(piv) if p.kind == "H"), None),
            "d_os_recent": bool(d_obos_hist) and min(d_obos_hist) <= self.d_os_pct,
            "d_ob_recent": bool(d_obos_hist) and max(d_obos_hist) >= self.d_ob_pct,
            "last_close": daily[-1].c,
        }

    # ---------- 主逻辑 ----------
    def on_bar(self, coin: str, candles: list[Candle], pos: ManagedPosition | None,
               now_ms: int) -> Signal | ExitSignal | StopUpdate | None:
        if len(candles) < 3:
            return None
        self._cur_coin = coin
        ctx = self._context(candles, now_ms)
        if ctx is None:
            return None
        if pos is not None:
            return self._manage(coin, candles, pos, ctx, now_ms)
        return self._entry(coin, candles, ctx)

    def _entry(self, coin: str, candles: list[Candle], ctx: dict) -> Signal | None:
        c, prev = candles[-1], candles[-2]
        px = c.c
        datr = ctx["datr"]
        closes = [x.c for x in candles]
        win = min(self.obos_win, max(20, len(closes) - self.obos_k - 3))
        pct = obos_percentile(closes, self.obos_k, win)
        if pct is None:
            return None
        bull_trigger = c.c > prev.h
        bear_trigger = c.c < prev.l

        # ---- A. 顺势回调 ----
        if "pullback" in self.setups:
            if (self.allowed("long") and ctx["regime"] == 1 and ctx["up_now"] and ctx["last_low"]
                    and ctx["last_close"] > ctx["up_now"]):
                support = max(ctx["up_now"], ctx["last_low"].px)
                if px - support <= self.near_atr * datr and pct <= self.os_pct and bull_trigger:
                    sl = min(ctx["up_now"], ctx["last_low"].px) - self.buf_atr * datr
                    if 0 < sl < px:
                        return self._signal(coin, "long", px, sl, "顺势回调做多", ctx, pct, "pullback")
            if (self.allowed("short") and ctx["regime"] == -1 and ctx["dn_now"] and ctx["last_high"]
                    and ctx["last_close"] < ctx["dn_now"]):
                resist = min(ctx["dn_now"], ctx["last_high"].px)
                if resist - px <= self.near_atr * datr and pct >= self.ob_pct and bear_trigger:
                    sl = max(ctx["dn_now"], ctx["last_high"].px) + self.buf_atr * datr
                    if sl > px:
                        return self._signal(coin, "short", px, sl, "顺势反弹做空", ctx, pct, "pullback")

        # ---- B. 长周期极值反转 ----
        if "reversal" in self.setups and (not self.trend_only or ctx["regime"] != 0):
            piv = ctx["piv"]
            if self.allowed("long") and ctx["pos"] <= self.extreme_zone and ctx["d_os_recent"] and bull_trigger \
                    and (not self.trend_only or ctx["regime"] == 1):
                lows = [p for p in piv if p.kind == "L"]
                higher_low = len(lows) >= 1 and lows[-1].px > ctx["lo"] * 1.0001
                broke_dn = ctx["dn_now"] is not None and ctx["last_close"] > ctx["dn_now"]
                if higher_low or broke_dn:
                    sl = ctx["lo"] - self.buf_atr * datr
                    if 0 < sl < px:
                        return self._signal(coin, "long", px, sl, "长周期低点反转做多", ctx, pct, "reversal")
            if self.allowed("short") and ctx["pos"] >= 1 - self.extreme_zone and ctx["d_ob_recent"] and bear_trigger \
                    and (not self.trend_only or ctx["regime"] == -1):
                highs = [p for p in piv if p.kind == "H"]
                lower_high = len(highs) >= 1 and highs[-1].px < ctx["hi"] * 0.9999
                broke_up = ctx["up_now"] is not None and ctx["last_close"] < ctx["up_now"]
                if lower_high or broke_up:
                    sl = ctx["hi"] + self.buf_atr * datr
                    if sl > px:
                        return self._signal(coin, "short", px, sl, "长周期高点反转做空", ctx, pct, "reversal")
        return None

    def _signal(self, coin, side, px, sl, reason, ctx, pct, setup) -> Signal:
        tp = None
        if self.tp_r:
            r = abs(px - sl)
            tp = px + float(self.tp_r) * r if side == "long" else px - float(self.tp_r) * r
            if tp <= 0:
                tp = None
        return Signal(
            coin=coin, side=side, entry=px, sl=sl, tp=tp, strategy=self.name,
            reason=f"{reason}｜日线{'多' if ctx['regime'] == 1 else '空' if ctx['regime'] == -1 else '震荡'}"
                   f" 长周期位置{ctx['pos']:.0%} 超买卖百分位{pct:.0%}",
            trail_dist=None, max_hold_ms=self.max_hold_ms,
            meta={"setup": setup, "regime": ctx["regime"], "cycle_pos": ctx["pos"], "obos_pct": pct,
                  "daily_atr": ctx["datr"], "long_cycle_low": ctx["lo"], "long_cycle_high": ctx["hi"]},
        )

    def _manage(self, coin: str, candles: list[Candle], pos: ManagedPosition, ctx: dict,
                now_ms: int) -> ExitSignal | StopUpdate | None:
        ex = self.time_exit(coin, pos, now_ms)
        if ex:
            return ex
        lg = pos.is_long
        setup = (pos.meta or {}).get("setup", "pullback")
        # 日线结构离场（仅顺势单；反转单交给止损/移动止损）
        if setup == "pullback":
            if lg and (ctx["regime"] == -1 or (ctx["up_now"] and ctx["last_close"] < ctx["up_now"] - self.buf_atr * ctx["datr"])):
                return ExitSignal(coin, self.name, "日线转空/有效跌破上升趋势线")
            if not lg and (ctx["regime"] == 1 or (ctx["dn_now"] and ctx["last_close"] > ctx["dn_now"] + self.buf_atr * ctx["datr"])):
                return ExitSignal(coin, self.name, "日线转多/有效突破下降趋势线")
        # 结构性移动止损：浮盈 ≥ trail_after_r × 初始风险后，跟随日内波段点
        init_r = pos.initial_risk or abs(pos.entry_px - pos.sl)
        px = candles[-1].c
        gain = (px - pos.entry_px) if lg else (pos.entry_px - px)
        # 本根 K 线内的最大有利价（用最高/最低价判断是否到过保本触发线）
        best = candles[-1].h if lg else candles[-1].l
        best_gain = max(gain, (best - pos.entry_px) if lg else (pos.entry_px - best))
        if init_r > 0 and self.breakeven_r is not None and best_gain >= float(self.breakeven_r) * init_r:
            be = pos.entry_px * (1 + self.breakeven_buffer_pct / 100) if lg else \
                pos.entry_px * (1 - self.breakeven_buffer_pct / 100)
            if (lg and pos.sl < be < px) or ((not lg) and pos.sl > be > px):
                if gain < self.trail_after_r * init_r:
                    return StopUpdate(coin, self.name, be, f"浮盈达 {float(self.breakeven_r):g}R，止损移至保本")
        if init_r <= 0 or gain < self.trail_after_r * init_r:
            return None
        piv = find_pivots(candles[-max(200, self.intra_k * 20):], self.intra_k)
        iatr = atr_last(candles, 14) or 0
        if lg:
            lows = [p for p in piv if p.kind == "L"]
            if not lows:
                return None
            new_sl = lows[-1].px - self.trail_buf_atr * iatr
            if new_sl > pos.sl and new_sl < px:
                return StopUpdate(coin, self.name, new_sl, "止损上移至最近日内波段低点下方")
        else:
            highs = [p for p in piv if p.kind == "H"]
            if not highs:
                return None
            new_sl = highs[-1].px + self.trail_buf_atr * iatr
            if new_sl < pos.sl and new_sl > px:
                return StopUpdate(coin, self.name, new_sl, "止损下移至最近日内波段高点上方")
        return None
