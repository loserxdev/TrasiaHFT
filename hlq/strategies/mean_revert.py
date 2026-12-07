"""均值回归：布林带 + RSI 超买超卖。

开仓（仅在 sessions 会话内）：
  - 多：收盘价 < 布林下轨 且 RSI < rsi_low；
  - 空：收盘价 > 布林上轨 且 RSI > rsi_high。
止损 = 入场 ∓ sl_atr*ATR；
止盈：tp == "mid" → 布林中轨；数字 → 入场 ± tp*ATR。
持仓中收盘价回到中轨（多：>= 中轨；空：<= 中轨）→ ExitSignal；最长持仓 max_hold_bars。

说明：日线及以上周期的 K 线收盘时刻（UTC 0 点）不在美股会话内，会话过滤对其没有意义，
因此 bar >= 1d 时跳过会话过滤（否则日线永远不会开仓）。
"""
from __future__ import annotations

from ..indicators import atr, bollinger, rsi
from ..market import INTERVAL_MS, Candle
from ..types import ExitSignal, ManagedPosition, Signal
from ._util import fnum, ok, valid_candles
from .base import Strategy


class MeanRevert(Strategy):
    type = "mean_revert"

    def __init__(self, name: str, cfg: dict):
        super().__init__(name, cfg)
        p = self.params
        self.bb_period = max(2, int(p.get("bb_period", 20)))
        self.bb_std = fnum(p.get("bb_std"), 2.0)
        self.rsi_period = max(1, int(p.get("rsi_period", 14)))
        self.rsi_low = fnum(p.get("rsi_low"), 25)
        self.rsi_high = fnum(p.get("rsi_high"), 75)
        self.atr_period = max(1, int(p.get("atr_period", 14)))
        self.sl_atr = fnum(p.get("sl_atr"), 1.5)
        self.tp = p.get("tp", "mid")
        self.max_hold_bars = p.get("max_hold_bars")

    def warmup_bars(self) -> int:
        return max(self.bb_period, self.rsi_period + 1, self.atr_period) + 1

    def session_ok(self, now_ms: int) -> bool:
        if self.bar_ms >= INTERVAL_MS["1d"]:
            return True
        return super().session_ok(now_ms)

    def on_bar(self, coin: str, candles: list[Candle], pos: ManagedPosition | None,
               now_ms: int) -> Signal | ExitSignal | None:
        if pos is not None:
            ex = self.time_exit(coin, pos, now_ms)
            if ex:
                return ex
        if len(candles) < self.warmup_bars() or not valid_candles(candles):
            return None
        closes = [c.c for c in candles]
        lo, mid, up = bollinger(closes, self.bb_period, self.bb_std)
        l1, m1, u1 = lo[-1], mid[-1], up[-1]
        if not (ok(l1) and ok(m1) and ok(u1)):
            return None
        close = closes[-1]

        if pos is not None:
            if pos.is_long and close >= m1:
                return ExitSignal(coin, self.name, "回归中轨")
            if not pos.is_long and close <= m1:
                return ExitSignal(coin, self.name, "回归中轨")
            return None

        if not self.session_ok(now_ms):
            return None
        r = rsi(closes, self.rsi_period)[-1]
        if not ok(r):
            return None
        if close < l1 and r < self.rsi_low and self.allowed("long"):
            side = "long"
        elif close > u1 and r > self.rsi_high and self.allowed("short"):
            side = "short"
        else:
            return None
        a = atr([c.h for c in candles], [c.l for c in candles], closes, self.atr_period)[-1]
        if not ok(a) or a <= 0 or self.sl_atr <= 0:
            return None
        sgn = 1 if side == "long" else -1
        sl = close - sgn * self.sl_atr * a
        if sl <= 0:
            return None
        if isinstance(self.tp, str) and self.tp.strip().lower() == "mid":
            tp = m1
        else:
            k = fnum(self.tp, 0.0)
            tp = close + sgn * k * a if k > 0 else None
        # 止盈必须在有利方向
        if tp is not None and (tp <= 0 or (tp - close) * sgn <= 0):
            tp = None
        mh = int(fnum(self.max_hold_bars, 0))
        return Signal(
            coin=coin, side=side, entry=close, sl=sl, tp=tp, strategy=self.name,
            reason=f"{'跌破下轨' if side == 'long' else '突破上轨'} RSI={r:.1f}",
            max_hold_ms=mh * self.bar_ms if mh > 0 else None,
            meta={"atr": a, "rsi": r, "bb_mid": m1, "bb_lo": l1, "bb_up": u1},
        )
