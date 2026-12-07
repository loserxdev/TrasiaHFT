"""趋势跟随：快慢 EMA 金叉/死叉 + 长周期 EMA 方向过滤。

开仓：
  - 多：fast 上穿 slow（上一根 fast<=slow，本根 fast>slow），且收盘价 > trend EMA；
  - 空：fast 下穿 slow，且收盘价 < trend EMA。
止损 = 入场 ∓ sl_atr*ATR；止盈 = 入场 ± tp_atr*ATR；移动止损距离 = trail_atr*ATR（1R 后由执行层激活）；
最长持仓 = max_hold_bars 根 K 线。
持仓中出现反向交叉 → ExitSignal。
"""
from __future__ import annotations

from ..indicators import atr, ema
from ..market import Candle
from ..types import ExitSignal, ManagedPosition, Signal
from ._util import fnum, ok, valid_candles
from .base import Strategy


class TrendEMA(Strategy):
    type = "trend_ema"

    def __init__(self, name: str, cfg: dict):
        super().__init__(name, cfg)
        p = self.params
        self.fast = max(1, int(p.get("fast", 20)))
        self.slow = max(self.fast + 1, int(p.get("slow", 50)))
        self.trend = max(0, int(p.get("trend", 200) or 0))   # 0 = 不做趋势过滤
        self.atr_period = max(1, int(p.get("atr_period", 14)))
        self.sl_atr = fnum(p.get("sl_atr"), 2.0)
        self.tp_atr = p.get("tp_atr", 4.0)
        self.trail_atr = p.get("trail_atr")
        self.max_hold_bars = p.get("max_hold_bars")

    def warmup_bars(self) -> int:
        # 需要 slow/trend EMA 在倒数第二根就已有值（判断交叉），ATR 同理
        return max(self.slow, self.trend, self.atr_period) + 2

    def on_bar(self, coin: str, candles: list[Candle], pos: ManagedPosition | None,
               now_ms: int) -> Signal | ExitSignal | None:
        if pos is not None:
            ex = self.time_exit(coin, pos, now_ms)
            if ex:
                return ex
        if len(candles) < self.warmup_bars() or not valid_candles(candles):
            return None
        closes = [c.c for c in candles]
        f = ema(closes, self.fast)
        s = ema(closes, self.slow)
        f1, f0, s1, s0 = f[-1], f[-2], s[-1], s[-2]
        if not all(ok(x) for x in (f1, f0, s1, s0)):
            return None
        cross_up = f0 <= s0 and f1 > s1
        cross_dn = f0 >= s0 and f1 < s1

        # 持仓中：反向交叉离场
        if pos is not None:
            if pos.is_long and cross_dn:
                return ExitSignal(coin, self.name, "反向交叉(死叉)")
            if not pos.is_long and cross_up:
                return ExitSignal(coin, self.name, "反向交叉(金叉)")
            return None

        if not (cross_up or cross_dn):
            return None
        close = closes[-1]
        if self.trend > 0:
            t = ema(closes, self.trend)[-1]
            if not ok(t):
                return None
        else:
            t = None
        a = atr([c.h for c in candles], [c.l for c in candles], closes, self.atr_period)[-1]
        if not ok(a) or a <= 0 or self.sl_atr <= 0:
            return None

        side = None
        if cross_up and (t is None or close > t) and self.allowed("long"):
            side = "long"
        elif cross_dn and (t is None or close < t) and self.allowed("short"):
            side = "short"
        if side is None:
            return None
        sgn = 1 if side == "long" else -1
        sl = close - sgn * self.sl_atr * a
        if sl <= 0:
            return None
        tp_mult = fnum(self.tp_atr, 0.0)
        tp = close + sgn * tp_mult * a if tp_mult > 0 else None
        if tp is not None and tp <= 0:
            tp = None
        trail_mult = fnum(self.trail_atr, 0.0)
        mh = int(fnum(self.max_hold_bars, 0))
        return Signal(
            coin=coin, side=side, entry=close, sl=sl, tp=tp, strategy=self.name,
            reason=f"EMA{self.fast}/{self.slow}{'金叉' if side == 'long' else '死叉'}"
                   + (f" 趋势EMA{self.trend}={t:.4g}" if t is not None else ""),
            trail_dist=trail_mult * a if trail_mult > 0 else None,
            max_hold_ms=mh * self.bar_ms if mh > 0 else None,
            meta={"atr": a, "fast": f1, "slow": s1, "trend": t},
        )
