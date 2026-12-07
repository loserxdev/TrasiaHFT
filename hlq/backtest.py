"""回测器：单品种策略逐 K 线回测、跨 DEX 配对回测、批量矩阵回测。

撮合规则（尽量保守）：
  - 信号在 K 线收盘产生，于下一根 K 线开盘价成交（不利方向加 slippage_bps），双边 taker 手续费；
  - 仓位 = 当前权益 × risk_per_trade_pct% / 每单位风险，再受 max_notional_per_symbol_usd、实际杠杆×权益 限制；
    实际杠杆 = min(策略 leverage, risk.max_leverage, 品种 max_leverage)；
  - 逐仓强平模拟：强平价 ≈ entry × (1 ∓ 1/杠杆 ± 维持保证金率)，维持保证金率 = 1/(2×品种最大杠杆)；
    盘中（或开盘跳空）先触及强平价则按强平计：损失 ≈ 全部逐仓保证金；
  - 盘中用 high/low 判断 TP/SL，同一根同时触及按 SL 计；开盘跳空越过止损按开盘价成交；
  - 移动止损：浮盈达到 1R 后激活，用本根 K 线极值更新，下一根起生效（避免盘中先后顺序未知带来的乐观偏差）；
  - ExitSignal / 最长持仓 → 下一根开盘平仓；回测结束时按最后收盘价平掉剩余仓位。
"""
from __future__ import annotations

import csv
import json
import logging
import math
import time
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from pathlib import Path

from .market import INTERVAL_MS, Candle, CandleStore, InfoClient
from .sessions import session_at
from .strategies import build_strategy
from .strategies.base import PairStrategy, Strategy
from .types import StopUpdate, ExitSignal, ManagedPosition, Signal, TradeRecord

log = logging.getLogger("hlq.backtest")

ROOT = Path(__file__).resolve().parent.parent
YEAR_MS = 365 * 86_400_000
DAY_MS = 86_400_000

# 5×23 制交易时段分组（按开仓时刻统计）
SESSION_GROUPS = [("overnight", "夜盘"), ("pre", "盘前"), ("regular", "盘中"), ("post", "盘后"), ("halt", "休市")]


def session_group(ms: int) -> str:
    """开仓时刻所属时段：overnight/pre/regular/post；break 与 closed 合并为 halt（休市）。"""
    try:
        s = session_at(ms)
    except Exception:  # noqa: BLE001
        return "halt"
    return "halt" if s in ("break", "closed") else s


# ---------------------------------------------------------------- 工具
def _f(x, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _fmt_ts(ms: int | None) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _risk_dict(risk) -> dict:
    if risk is None:
        return {}
    if is_dataclass(risk):
        return asdict(risk)
    return dict(risk)


def clean_candles(candles: list[Candle]) -> list[Candle]:
    """去掉价格 <=0 / 非有限值 / 重复时间戳的 K 线，并按时间排序。"""
    seen: set[int] = set()
    out = []
    for c in sorted(candles or [], key=lambda x: x.t):
        if c.t in seen:
            continue
        vals = (c.o, c.h, c.l, c.c)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in vals):
            continue
        seen.add(c.t)
        # 修正 high/low 与 open/close 不一致的脏数据
        h = max(c.h, c.o, c.c)
        l = min(c.l, c.o, c.c)
        out.append(Candle(c.t, c.o, h, l, c.c, c.v) if (h != c.h or l != c.l) else c)
    return out


def _infer_bar_ms(candles: list[Candle]) -> int:
    if len(candles) < 2:
        return 60_000
    ds = sorted(candles[i + 1].t - candles[i].t for i in range(min(len(candles) - 1, 200)))
    return max(1, ds[len(ds) // 2])


# ---------------------------------------------------------------- 结果
@dataclass
class BacktestResult:
    strategy: str
    coin: str
    interval: str
    trades: list[TradeRecord] = field(default_factory=list)
    equity_curve: list[tuple[int, float]] = field(default_factory=list)
    initial_capital: float = 10000.0
    bar_ms: int = 60_000
    start_ms: int | None = None
    end_ms: int | None = None
    n_bars: int = 0
    notes: list[str] = field(default_factory=list)
    liquidations: int = 0
    leverage: float | None = None

    # ---- 基础量 ----
    @property
    def final_equity(self) -> float:
        return self.equity_curve[-1][1] if self.equity_curve else self.initial_capital

    def round_trips(self) -> list[TradeRecord]:
        """把同一 pair_id 的两条腿合并为一笔（配对回测），普通交易原样返回。"""
        out: list[TradeRecord] = []
        groups: dict[str, TradeRecord] = {}
        for t in self.trades:
            if not t.pair_id:
                out.append(t)
                continue
            g = groups.get(t.pair_id)
            if g is None:
                g = TradeRecord(t.account, t.strategy, t.coin, t.side, t.size, t.entry_px, t.exit_px,
                                t.opened_ms, t.closed_ms, 0.0, 0.0, t.reason, t.pair_id)
                groups[t.pair_id] = g
                out.append(g)
            g.pnl += t.pnl
            g.fees += t.fees
        return out

    # ---- 指标 ----
    @property
    def total_return_pct(self) -> float:
        if self.initial_capital <= 0:
            return 0.0
        return (self.final_equity / self.initial_capital - 1) * 100

    @property
    def annual_return_pct(self) -> float:
        if not self.equity_curve or self.initial_capital <= 0:
            return 0.0
        dur = (self.equity_curve[-1][0] - self.equity_curve[0][0]) + self.bar_ms
        if dur <= 0:
            return 0.0
        ratio = self.final_equity / self.initial_capital
        if ratio <= 0:
            return -100.0
        try:
            return (math.exp(math.log(ratio) * YEAR_MS / dur) - 1) * 100
        except OverflowError:
            return float("inf")

    @property
    def max_drawdown_pct(self) -> float:
        peak = self.initial_capital
        mdd = 0.0
        for _, e in self.equity_curve:
            peak = max(peak, e)
            if peak > 0:
                mdd = max(mdd, (peak - e) / peak)
        return mdd * 100

    @property
    def sharpe(self) -> float:
        eq = [self.initial_capital] + [e for _, e in self.equity_curve]
        rets = [(eq[i] / eq[i - 1] - 1) for i in range(1, len(eq)) if eq[i - 1] > 0]
        if len(rets) < 2:
            return 0.0
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
        sd = math.sqrt(var)
        if sd <= 1e-15:
            return 0.0
        return m / sd * math.sqrt(YEAR_MS / max(1, self.bar_ms))

    def _stats(self, trades: list[TradeRecord]) -> dict:
        n = len(trades)
        wins = [t.pnl for t in trades if t.pnl > 0]
        losses = [t.pnl for t in trades if t.pnl <= 0]
        gp, gl = sum(wins), -sum(losses)
        avg_w = gp / len(wins) if wins else 0.0
        avg_l = gl / len(losses) if losses else 0.0
        hold = [(t.closed_ms - t.opened_ms) / 3_600_000 for t in trades]
        return {
            "n": n,
            "win_rate": len(wins) / n * 100 if n else 0.0,
            "payoff": (avg_w / avg_l) if avg_l > 0 else (float("inf") if avg_w > 0 else 0.0),
            "pf": (gp / gl) if gl > 0 else (float("inf") if gp > 0 else 0.0),
            "pnl": sum(t.pnl for t in trades),
            "fees": sum(t.fees for t in trades),
            "avg_hold_h": sum(hold) / n if n else 0.0,
        }

    def session_stats(self) -> dict[str, dict]:
        """按开仓时段统计 {时段: {"n", "pnl", "win_rate"}}。"""
        out = {k: {"n": 0, "pnl": 0.0, "wins": 0} for k, _ in SESSION_GROUPS}
        for t in self.round_trips():
            g = out[session_group(t.opened_ms)]
            g["n"] += 1
            g["pnl"] += t.pnl
            g["wins"] += 1 if t.pnl > 0 else 0
        for g in out.values():
            g["win_rate"] = g["wins"] / g["n"] * 100 if g["n"] else 0.0
        return out

    def summary(self) -> dict:
        rts = self.round_trips()
        a = self._stats(rts)
        lo = self._stats([t for t in rts if t.side == "long"])
        sh = self._stats([t for t in rts if t.side == "short"])
        r2 = lambda x: round(x, 2) if math.isfinite(x) else x  # noqa: E731
        return {
            "策略": self.strategy,
            "品种": self.coin,
            "周期": self.interval,
            "数据起": _fmt_ts(self.start_ms),
            "数据止": _fmt_ts(self.end_ms),
            "K线数": self.n_bars,
            "覆盖天数": round(((self.end_ms or 0) - (self.start_ms or 0)) / DAY_MS, 1) if self.start_ms else 0,
            "初始资金": round(self.initial_capital, 2),
            "期末权益": round(self.final_equity, 2),
            "总收益%": r2(self.total_return_pct),
            "年化%": r2(self.annual_return_pct),
            "最大回撤%": r2(self.max_drawdown_pct),
            "夏普": r2(self.sharpe),
            "交易数": a["n"],
            "胜率%": r2(a["win_rate"]),
            "盈亏比": r2(a["payoff"]),
            "利润因子": r2(a["pf"]),
            "总手续费": round(a["fees"], 2),
            "平均持仓(小时)": r2(a["avg_hold_h"]),
            "多头交易数": lo["n"],
            "多头胜率%": r2(lo["win_rate"]),
            "多头盈亏": round(lo["pnl"], 2),
            "空头交易数": sh["n"],
            "空头胜率%": r2(sh["win_rate"]),
            "空头盈亏": round(sh["pnl"], 2),
            "杠杆": round(self.leverage, 2) if self.leverage else "-",
            "强平次数": self.liquidations,
            **{f"{cn}笔数": st["n"] for (k, cn), st in zip(SESSION_GROUPS, self.session_stats().values())},
            **{f"{cn}盈亏": round(st["pnl"], 2) for (k, cn), st in zip(SESSION_GROUPS, self.session_stats().values())},
            "备注": "；".join(self.notes),
        }

    def print_report(self) -> None:
        s = self.summary()
        width = max(_wlen(k) for k in s) + 2
        print(f"===== 回测报告：{self.strategy} @ {self.coin} [{self.interval}] =====")
        for k, v in s.items():
            if k == "备注" and not v or k.endswith("笔数") and k[:2] in dict(SESSION_GROUPS).values() \
                    or k.endswith("盈亏") and k[:2] in dict(SESSION_GROUPS).values():
                continue
            print(f"  {_pad(k, width)} {v}")
        print("  -- 按开仓时段（纽约时间，5×23 制）--")
        print(f"  {_pad('时段', 8)} {_pad('笔数', 6)} {_pad('胜率%', 8)} 盈亏")
        for (k, cn), st in zip(SESSION_GROUPS, self.session_stats().values()):
            print(f"  {_pad(cn, 8)} {_pad(str(st['n']), 6)} {_pad(f'{st["win_rate"]:.1f}', 8)} {st['pnl']:.2f}")
        print("=" * 48)


# ---------------------------------------------------------------- 单品种回测
def _pos_from(o: dict) -> ManagedPosition:
    return ManagedPosition(
        coin=o["coin"], side=o["side"], size=o["size"], entry_px=o["entry"], sl=o["sl"], tp=o["tp"],
        strategy=o["strategy"], opened_ms=o["opened_ms"], trail_dist=o["trail_dist"],
        max_hold_ms=o["max_hold_ms"], best_px=o["best"], initial_risk=o["init_risk"],
        meta=o.get("meta") or {},
    )


def run_backtest(strategy: Strategy, coin: str, candles: list[Candle], costs: dict, risk: dict,
                 capital: float = 10000, asset_max_leverage: int | None = None,
                 fee_rate: float | None = None) -> BacktestResult:
    """单品种逐 K 线回测。asset_max_leverage = 交易所品种最大杠杆（未知传 None，则按账户上限估算维持保证金）。
    fee_rate = 该品种实际 taker 费率（小数，由 FeeModel 按 growth mode / deployerFeeScale 计算）；None 用 costs.taker_fee_bps。
    仓位按"止损距离 + 往返成本"计算风险，止损出局的亏损 ≈ 风险预算（含手续费）。"""
    costs = costs or {}
    rk = _risk_dict(risk)
    fee = fee_rate if fee_rate is not None else _f(costs.get("taker_fee_bps"), 4.5) / 1e4
    slip = _f(costs.get("slippage_bps"), 3) / 1e4
    risk_pct = _f(rk.get("risk_per_trade_pct"), 0.5) / 100
    max_notional = _f(rk.get("max_notional_per_symbol_usd"), float("inf")) or float("inf")
    max_lev = _f(rk.get("max_leverage"), 5) or 5
    strat_lev = _f(getattr(strategy, "leverage", None), 0) or max_lev
    asset_lev = _f(asset_max_leverage, 0) or None
    lev = max(1.0, min(strat_lev, max_lev, asset_lev or float("inf")))
    mmr = 1 / (2 * (asset_lev or max(max_lev, lev)))
    liq_dist = 1 / lev - mmr            # 相对入场价的强平距离（比例）
    capital = _f(capital, 10000)

    raw_n = len(candles or [])
    cs = clean_candles(candles)
    try:
        bar_ms = strategy.bar_ms
    except (KeyError, AttributeError):
        bar_ms = _infer_bar_ms(cs)
    res = BacktestResult(strategy=strategy.name, coin=coin, interval=getattr(strategy, "interval", "?"),
                         initial_capital=capital, bar_ms=bar_ms, n_bars=len(cs),
                         start_ms=cs[0].t if cs else None, end_ms=cs[-1].t if cs else None)
    if raw_n != len(cs):
        res.notes.append(f"剔除无效K线 {raw_n - len(cs)} 根")
    if not cs:
        res.notes.append("无数据")
        return res
    gaps = sum(1 for i in range(1, len(cs)) if cs[i].t - cs[i - 1].t > bar_ms * 1.5)
    if gaps:
        res.notes.append(f"K线缺口 {gaps} 处")

    warm = max(1, int(strategy.warmup_bars()))
    lb = int(getattr(strategy, "lookback_bars", lambda: 0)() or 0)
    win = max(warm * 3, warm + 1, lb)
    if len(cs) < warm:
        res.notes.append(f"K线不足预热长度 {warm}")

    cash = capital               # 已实现权益
    pos: dict | None = None
    pending_entry: Signal | None = None
    pending_exit: str | None = None
    blocked_by_session = 0

    def close_pos(px_raw: float, t: int, reason: str) -> None:
        nonlocal cash, pos
        o = pos
        sgn = 1 if o["side"] == "long" else -1
        px = px_raw * (1 - sgn * slip)
        fees = o["size"] * px * fee
        pnl_gross = (px - o["entry"]) * o["size"] * sgn
        pnl = pnl_gross - fees - o["entry_fee"]
        cash += pnl_gross - fees
        res.trades.append(TradeRecord("backtest", strategy.name, coin, o["side"], o["size"], o["entry"], px,
                                      o["opened_ms"], t, pnl, fees + o["entry_fee"], reason))
        pos = None

    def liquidate(t: int) -> None:
        """按强平价平仓，并额外扣除维持保证金（强平清算损失），总亏损约等于逐仓保证金。"""
        nonlocal cash, pos, n_liq
        o = pos
        sgn = 1 if o["side"] == "long" else -1
        px = o["liq"]
        penalty = mmr * o["size"] * o["entry"]
        pnl_gross = (px - o["entry"]) * o["size"] * sgn - penalty
        cash += pnl_gross
        n_liq += 1
        res.trades.append(TradeRecord("backtest", strategy.name, coin, o["side"], o["size"], o["entry"], px,
                                      o["opened_ms"], t, pnl_gross - o["entry_fee"], o["entry_fee"], "强平"))
        pos = None

    n_liq = 0
    for i, c in enumerate(cs):
        # ---- 1. 开盘：执行挂起的平仓 / 开仓 ----
        if pending_exit and pos:
            close_pos(c.o, c.t, pending_exit)
        pending_exit = None
        if pending_entry is not None and pos is None:
            sig = pending_entry
            sgn = 1 if sig.side == "long" else -1
            fill = c.o * (1 + sgn * slip)
            rpu = (fill - sig.sl) * sgn
            tp_ok = sig.tp is None or (sig.tp - fill) * sgn > 0
            equity = cash
            if rpu > 0 and tp_ok and equity > 0:
                rpu_net = rpu + fill * 2 * (fee + slip)   # 单位风险含往返手续费+滑点
                size = equity * risk_pct / rpu_net
                # 按笔安全杠杆：保证止损在强平价之前（止损距离留 20% 余量 + 维持保证金率），与实盘 RiskManager 一致
                sl_frac = rpu / fill
                safe_lev = max(1.0, math.floor(1 / (sl_frac * 1.2 + mmr))) if sl_frac > 0 else lev
                t_lev = min(lev, safe_lev)
                t_liq_dist = 1 / t_lev - mmr
                cap_notional = min(max_notional, t_lev * equity)
                if size * fill > cap_notional:
                    size = cap_notional / fill
                if size > 0:
                    ef = size * fill * fee
                    cash -= ef
                    pos = {"coin": coin, "side": sig.side, "size": size, "entry": fill, "sl": sig.sl,
                           "tp": sig.tp, "strategy": strategy.name, "opened_ms": c.t,
                           "trail_dist": sig.trail_dist, "max_hold_ms": sig.max_hold_ms,
                           "best": fill, "init_risk": rpu, "entry_fee": ef, "fresh": True,
                           "liq": fill * (1 - sgn * t_liq_dist) if t_liq_dist > 0 else None, "lev": t_lev,
                           "trail_on": False, "meta": dict(sig.meta or {})}
        pending_entry = None

        # ---- 2. 盘中：跳空 / TP / SL ----
        if pos:
            o = pos
            lg = o["side"] == "long"
            sl, tp = o["sl"], o["tp"]
            liq = o["liq"]
            if liq is not None and (c.o <= liq if lg else c.o >= liq):
                liquidate(c.t)
            elif not o["fresh"] and (c.o <= sl if lg else c.o >= sl):
                close_pos(c.o, c.t, "跳空止损")
            elif not o["fresh"] and tp is not None and (c.o >= tp if lg else c.o <= tp):
                close_pos(c.o, c.t, "跳空止盈")
            else:
                hit_sl = c.l <= sl if lg else c.h >= sl
                hit_tp = tp is not None and (c.h >= tp if lg else c.l <= tp)
                trailed = o["trail_on"]
                # 强平价比止损更靠近入场价 → 不利波动先触及强平
                liq_first = liq is not None and ((liq > sl) if lg else (liq < sl))
                hit_liq = liq is not None and (c.l <= liq if lg else c.h >= liq)
                if hit_liq and (liq_first or not hit_sl):
                    liquidate(c.t)
                elif hit_sl:
                    close_pos(sl, c.t, "移动止损" if trailed else ("止损(同根双触)" if hit_tp else "止损"))
                elif hit_tp:
                    close_pos(tp, c.t, "止盈")
            if pos:
                pos["fresh"] = False
                # 移动止损：用本根极值更新，下一根生效
                td = pos["trail_dist"]
                if lg:
                    pos["best"] = max(pos["best"], c.h)
                else:
                    pos["best"] = min(pos["best"], c.l)
                if td and td > 0 and pos["init_risk"] > 0:
                    gain = (pos["best"] - pos["entry"]) * (1 if lg else -1)
                    if gain >= pos["init_risk"]:
                        pos["trail_on"] = True
                        if lg:
                            pos["sl"] = max(pos["sl"], pos["best"] - td)
                        else:
                            pos["sl"] = min(pos["sl"], pos["best"] + td)

        # ---- 3. 收盘：策略决策 ----
        close_t = c.t + bar_ms
        if i + 1 >= warm and i + 1 < len(cs):
            window = cs[max(0, i + 1 - win): i + 1]
            mp = _pos_from(pos) if pos else None
            try:
                out = strategy.on_bar(coin, window, mp, close_t)
            except Exception as e:  # noqa: BLE001
                log.warning("策略 %s 在 %s 处异常: %s", strategy.name, _fmt_ts(c.t), e)
                out = None
            if isinstance(out, StopUpdate) and pos:
                lg_ = pos["side"] == "long"
                if (lg_ and out.new_sl > pos["sl"] and out.new_sl < c.c) or \
                        (not lg_ and out.new_sl < pos["sl"] and out.new_sl > c.c):
                    pos["sl"] = out.new_sl
                    pos["trail_on"] = True
            elif isinstance(out, ExitSignal) and pos:
                pending_exit = out.reason or "离场信号"
            elif isinstance(out, Signal) and pos is None and out.sl > 0 and out.risk_per_unit > 0:
                # 开仓时段过滤：以信号时刻（本根收盘 = 下一根开盘）判断
                if strategy.session_ok(close_t):
                    pending_entry = out
                else:
                    blocked_by_session += 1
            if pos and pending_exit is None and pos["max_hold_ms"] and close_t - pos["opened_ms"] >= pos["max_hold_ms"]:
                pending_exit = "max_hold"

        # ---- 4. 权益（按收盘价盯市）----
        eq = cash
        if pos:
            sgn = 1 if pos["side"] == "long" else -1
            eq += (c.c - pos["entry"]) * pos["size"] * sgn
        res.equity_curve.append((c.t, eq))

    if pos:
        close_pos(cs[-1].c, cs[-1].t + bar_ms, "回测结束平仓")
        res.equity_curve[-1] = (cs[-1].t, cash)
    res.liquidations = n_liq
    res.leverage = lev
    if blocked_by_session:
        res.notes.append(f"时段过滤拦截信号 {blocked_by_session} 次")
    return res


# ---------------------------------------------------------------- 配对回测
def run_pair_backtest(strategy: PairStrategy, candles_a: list[Candle], candles_b: list[Candle],
                      costs: dict, notional: float, capital: float | None = None,
                      coin_a: str = "A", coin_b: str = "B") -> BacktestResult:
    """跨 DEX 价差回测：按时间戳对齐两腿收盘价，第 i 根收盘用 decide() 决策，第 i+1 根收盘价成交（不偷看）。
    每笔配对 4 次 taker 手续费 + 每腿滑点。capital 默认 = 2 × notional（1 倍杠杆全额保证金）。"""
    costs = costs or {}
    fee = _f(costs.get("taker_fee_bps"), 4.5) / 1e4
    slip = _f(costs.get("slippage_bps"), 3) / 1e4
    notional = _f(notional, 500)
    capital = _f(capital, 0) or notional * 2
    ca = {c.t: c.c for c in clean_candles(candles_a)}
    cb = {c.t: c.c for c in clean_candles(candles_b)}
    ts = sorted(set(ca) & set(cb))
    bar_ms = _infer_bar_ms([Candle(t, 1, 1, 1, 1, 0) for t in ts]) if len(ts) > 1 else 60_000
    iv = getattr(strategy, "interval", "?")
    if iv in INTERVAL_MS:
        bar_ms = INTERVAL_MS[iv]
    res = BacktestResult(strategy=strategy.name, coin=f"{coin_a}|{coin_b}", interval=iv,
                         initial_capital=capital, bar_ms=bar_ms, n_bars=len(ts),
                         start_ms=ts[0] if ts else None, end_ms=ts[-1] if ts else None)
    if not ts:
        res.notes.append("两腿无对齐数据")
        return res
    res.notes.append(f"对齐K线 {len(ts)} 根（A {len(ca)} / B {len(cb)}）")
    cash = capital
    pos: dict | None = None
    pending: str | None = None
    n_pair = 0

    def do_close(t: int, pa: float, pb: float, reason: str) -> None:
        nonlocal cash, pos
        o = pos
        d = o["dir"]
        xa = pa * (1 - d * slip)          # 平 A：多 A 卖出 / 空 A 买入
        xb = pb * (1 + d * slip)
        fa, fb = o["sa"] * xa * fee, o["sb"] * xb * fee
        pnl_a = (xa - o["ea"]) * o["sa"] * d
        pnl_b = (o["eb"] - xb) * o["sb"] * d
        cash += pnl_a + pnl_b - fa - fb
        side_a, side_b = ("long", "short") if d > 0 else ("short", "long")
        res.trades.append(TradeRecord("backtest", strategy.name, coin_a, side_a, o["sa"], o["ea"], xa,
                                      o["t"], t, pnl_a - fa - o["fa"], fa + o["fa"], reason, o["id"]))
        res.trades.append(TradeRecord("backtest", strategy.name, coin_b, side_b, o["sb"], o["eb"], xb,
                                      o["t"], t, pnl_b - fb - o["fb"], fb + o["fb"], reason, o["id"]))
        pos = None

    for i, t in enumerate(ts):
        pa, pb = ca[t], cb[t]
        # 执行上一根的决策
        if pending:
            if pending == "close" and pos:
                do_close(t, pa, pb, pos.get("why", "close"))
            elif pending in ("open_long_a", "open_short_a") and pos is None:
                d = 1 if pending == "open_long_a" else -1
                ea, eb = pa * (1 + d * slip), pb * (1 - d * slip)
                sa, sb = notional / ea, notional / eb
                fa, fb = sa * ea * fee, sb * eb * fee
                cash -= fa + fb
                n_pair += 1
                pos = {"dir": d, "ea": ea, "eb": eb, "sa": sa, "sb": sb, "fa": fa, "fb": fb, "t": t,
                       "id": f"pair{n_pair}"}
            pending = None
        spread = (pa / pb - 1) * 1e4
        if i + 1 < len(ts):
            d = pos["dir"] if pos else 0
            held = t - pos["t"] if pos else 0
            act = strategy.decide(spread, d, held)
            if act == "close" and pos:
                pending = "close"
                pos["why"] = f"平仓 spread={spread:.1f}bp"
            elif act in ("open_long_a", "open_short_a") and pos is None:
                pending = act
        eq = cash
        if pos:
            d = pos["dir"]
            eq += (pa - pos["ea"]) * pos["sa"] * d + (pos["eb"] - pb) * pos["sb"] * d
        res.equity_curve.append((t, eq))
    if pos:
        do_close(ts[-1], ca[ts[-1]], cb[ts[-1]], "回测结束平仓")
        res.equity_curve[-1] = (ts[-1], cash)
    return res


# ---------------------------------------------------------------- 数据
def fetch_candles_for_backtest(store: CandleStore, coin: str, interval: str, days: float) -> list[Candle]:
    """先增量同步再从本地库读取最近 days 天的已收盘 K 线。
    注意：官方每个品种每个周期只提供最近 5000 根，实际覆盖区间以返回数据为准（见报告“数据起/止”）。"""
    if interval not in INTERVAL_MS:
        raise ValueError(f"不支持的周期 {interval}")
    try:
        n = store.sync(coin, interval, lookback_bars=5000)
        log.info("同步 %s %s：写入 %d 根", coin, interval, n)
    except Exception as e:  # noqa: BLE001
        log.warning("同步 %s %s 失败（使用本地缓存）: %s", coin, interval, e)
    start = int(time.time() * 1000 - _f(days, 30) * DAY_MS)
    cs = store.get(coin, interval, start=start)
    if cs:
        got_days = (cs[-1].t - cs[0].t) / DAY_MS
        if got_days < _f(days, 30) * 0.9:
            log.info("%s %s 请求 %s 天，实际仅覆盖 %.1f 天（%s ~ %s，%d 根；官方限最近 5000 根）",
                     coin, interval, days, got_days, _fmt_ts(cs[0].t), _fmt_ts(cs[-1].t), len(cs))
    return cs


def _make_store(cfg_store) -> CandleStore:
    st = getattr(cfg_store, "settings", {}) or {}
    net = (st.get("universe") or {}).get("network", "mainnet")
    api = cfg_store.api_url(net) if hasattr(cfg_store, "api_url") else "https://api.hyperliquid.xyz"
    state_dir = ROOT / ((st.get("engine") or {}).get("state_dir", "state"))
    return CandleStore(InfoClient(api), state_dir / "candles.db")


def _fmt_cell(v) -> str:
    if isinstance(v, float):
        return f"{v:.2f}" if math.isfinite(v) else ("inf" if v > 0 else "-inf")
    return str(v)


def run_suite(cfg_store, strategies: list[str], coins: list[str], intervals: list[str] | None, days: float,
              store: CandleStore | None = None, capital: float | None = None,
              out_root: str | Path | None = None, account: str | None = None,
              asset_leverage: dict[str, int] | None = None) -> list[dict]:
    """批量回测 策略 × 品种 × 周期 矩阵。
    - intervals=None 用各策略配置的周期，否则覆盖；列表中可写 "config" 表示该策略配置的周期（如 ["config", "1h"]）；
    - 风控参数：account 指定账户名则统一使用该账户 risk；否则每个策略自动使用第一个引用它的账户的 risk，
      都没有引用则用 accounts.yaml defaults.risk；初始资金 = capital 或该 risk 的 capital_usd / paper_capital_usd；
    - 品种最大杠杆：asset_leverage 未提供时尝试从交易所元数据读取（失败则仅按策略/账户杠杆）；
    - cross_dex_arb 类型：对每个品种的 ticker 在 params.dexs 前两个 DEX 之间做配对回测；
    - 输出汇总排行（按总收益%），明细写入 state/backtests/<时间戳>/（trades_*.csv、equity_*.csv、summary.csv、summary.json）。
    返回 summary 字典列表。"""
    from .config import RiskConfig

    store = store or _make_store(cfg_store)
    costs = dict(getattr(cfg_store, "costs", {}) or {})
    defaults = ((getattr(cfg_store, "accounts_doc", {}) or {}).get("defaults") or {}).get("risk") or {}

    def risk_for(sname: str) -> tuple[str, dict, float]:
        accs = []
        try:
            accs = cfg_store.accounts(include_disabled=True)
        except Exception:  # noqa: BLE001
            pass
        acc = None
        if account:
            acc = next((a for a in accs if a.name == account), None)
            if acc is None:
                print(f"[警告] 找不到账户 {account}，使用默认风控")
        else:
            acc = next((a for a in accs if a.enabled and sname in a.strategies), None) or \
                next((a for a in accs if sname in a.strategies), None)
        rcfg = acc.risk if acc else RiskConfig.from_dict(defaults)
        # 风险档位（profiles.yaml）：defaults < profile < 账户 risk
        prof = (acc.raw or {}).get("profile") if acc else None
        if prof:
            try:
                import yaml
                from .config import deep_merge
                pdoc = yaml.safe_load((Path(cfg_store.dir) / "profiles.yaml").read_text()) or {}
                merged = deep_merge(deep_merge(defaults, (pdoc.get(prof) or {}).get("risk") or {}),
                                    (acc.raw or {}).get("risk") or {})
                rcfg = RiskConfig.from_dict(merged)
            except Exception as e:  # noqa: BLE001
                log.warning("读取风险档位 %s 失败（使用账户 risk）: %s", prof, e)
        cap_ = _f(capital, 0) or _f(rcfg.capital_usd, 0) or _f(rcfg.paper_capital_usd, 10000)
        return (acc.name if acc else "defaults"), asdict(rcfg), cap_

    lev_map = dict(asset_leverage or {})
    fee_map: dict[str, float] = {}   # 品种实际 taker 费率（growth mode / deployerFeeScale）
    if asset_leverage is None:
        try:
            from .market import MarketData
            md = MarketData(store.info)
            md.refresh(sorted({c.split(":", 1)[0] for c in coins if ":" in c} |
                              {d for n in strategies for d in
                               (((cfg_store.strategies or {}).get(n) or {}).get("params") or {}).get("dexs", [])}))
            lev_map = {k: a.max_leverage for k, a in md.assets.items()}
            from .fees import FeeModel
            fm = FeeModel.from_costs(costs)
            fee_map.update({k: fm.taker_rate(a) for k, a in md.assets.items()})
        except Exception as e:  # noqa: BLE001
            log.warning("读取品种元数据失败（忽略品种杠杆上限 / 使用统一费率）: %s", e)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(out_root) if out_root else ROOT / "state" / "backtests" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    cache: dict[tuple[str, str], list[Candle]] = {}

    def candles(coin: str, iv: str) -> list[Candle]:
        k = (coin, iv)
        if k not in cache:
            cache[k] = fetch_candles_for_backtest(store, coin, iv, days)
        return cache[k]

    summaries: list[dict] = []
    for sname in strategies:
        scfg = (cfg_store.strategies or {}).get(sname)
        if not scfg:
            print(f"[跳过] 找不到策略配置 {sname}")
            continue
        ivs: list[str] = []
        for iv in (intervals or ["config"]):
            iv = scfg.get("interval", "15m") if iv in (None, "config") else iv
            if iv not in ivs:
                ivs.append(iv)
        acc_name, risk, cap = risk_for(sname)
        for iv in ivs:
            if iv not in INTERVAL_MS:
                print(f"[跳过] 不支持的周期 {iv}")
                continue
            cfg = dict(scfg)
            cfg["interval"] = iv
            try:
                strat = build_strategy(sname, cfg)
            except ValueError as e:
                print(f"[跳过] {e}")
                continue
            if isinstance(strat, PairStrategy):
                dexs = list(strat.params.get("dexs") or ["xyz", "io"])[:2]
                done: set[str] = set()
                for coin in coins:
                    tk = coin.split(":", 1)[-1]
                    if tk in done or len(dexs) < 2:
                        continue
                    done.add(tk)
                    a, b = f"{dexs[0]}:{tk}", f"{dexs[1]}:{tk}"
                    if lev_map and (a not in lev_map or b not in lev_map):
                        print(f"[跳过] 配对 {a} / {b}：交易所无此合约")
                        continue
                    t0 = time.time()
                    r = run_pair_backtest(strat, candles(a, iv), candles(b, iv), costs,
                                          _f(strat.params.get("notional_usd"), 500), coin_a=a, coin_b=b)
                    summaries.append(_save(r, out_dir, time.time() - t0, acc_name))
            else:
                for coin in coins:
                    t0 = time.time()
                    r = run_backtest(strat, coin, candles(coin, iv), costs, risk, cap,
                                     asset_max_leverage=lev_map.get(coin), fee_rate=fee_map.get(coin))
                    if coin in fee_map:
                        r.notes.append(f"taker 费率 {fee_map[coin] * 1e4:.2f}bp/边")
                    summaries.append(_save(r, out_dir, time.time() - t0, acc_name))

    ranked = sorted(summaries, key=lambda s: s.get("总收益%", 0) if isinstance(s.get("总收益%"), (int, float))
                    and math.isfinite(s.get("总收益%")) else -1e18, reverse=True)
    cols = ["策略", "品种", "周期", "覆盖天数", "K线数", "交易数", "总收益%", "年化%", "最大回撤%", "夏普",
            "胜率%", "盈亏比", "利润因子", "平均持仓(小时)", "杠杆", "强平次数"]
    print(f"\n===== 回测汇总排行（{len(ranked)} 组，按总收益%）明细目录: {out_dir} =====")
    rows = [[_fmt_cell(s.get(c, "")) for c in cols] for s in ranked]
    widths = [max(_wlen(c), *(_wlen(r[j]) for r in rows)) if rows else _wlen(c) for j, c in enumerate(cols)]
    print("  ".join(_pad(c, widths[j]) for j, c in enumerate(cols)))
    for r in rows:
        print("  ".join(_pad(v, widths[j]) for j, v in enumerate(r)))
    for s in ranked:
        if s.get("备注"):
            print(f"  * {s['策略']} {s['品种']} {s['周期']}: {s['备注']}")
    print("  提示：官方 K 线接口每个品种每个周期只提供最近 5000 根，实际回测区间见“覆盖天数”。")

    with open(out_dir / "summary.json", "w", encoding="utf-8") as f:
        json.dump(ranked, f, ensure_ascii=False, indent=2, default=str)
    if ranked:
        keys = list(ranked[0].keys())
        with open(out_dir / "summary.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for s in ranked:
                w.writerow(s)
    return ranked


def _wlen(s: str) -> int:
    """显示宽度（中文按 2 计）。"""
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in str(s))


def _pad(s: str, w: int) -> str:
    return str(s) + " " * max(0, w - _wlen(s))


def _save(r: BacktestResult, out_dir: Path, secs: float, account: str = "") -> dict:
    s = r.summary()
    s["风控账户"] = account
    s["耗时(秒)"] = round(secs, 2)
    safe = f"{r.strategy}_{r.coin}_{r.interval}".replace(":", "-").replace("|", "_vs_").replace("/", "-")
    with open(out_dir / f"trades_{safe}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["策略", "品种", "方向", "数量", "开仓价", "平仓价", "开仓时间UTC", "平仓时间UTC",
                    "盈亏", "手续费", "原因", "配对ID"])
        for t in r.trades:
            w.writerow([t.strategy, t.coin, t.side, f"{t.size:.6g}", f"{t.entry_px:.6g}", f"{t.exit_px:.6g}",
                        _fmt_ts(t.opened_ms), _fmt_ts(t.closed_ms), f"{t.pnl:.4f}", f"{t.fees:.4f}",
                        t.reason, t.pair_id or ""])
    with open(out_dir / f"equity_{safe}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["时间UTC", "权益"])
        for t, e in r.equity_curve:
            w.writerow([_fmt_ts(t), f"{e:.4f}"])
    return s
