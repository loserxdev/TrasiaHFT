"""开盘区间突破（Opening Range Breakout）。

- 开盘区间：纽约时间 9:30 起 range_minutes 分钟内所有 K 线的最高/最低价；
- 区间结束后、flat_at_et 之前：
    收盘价 > high*(1+buffer_pct/100) → 做多；收盘价 < low*(1-buffer_pct/100) → 做空；
- 交易日按 base.trading_day 判定（5×23 制：21:00 ET 之后的夜盘归属下一交易日，周末顺延）；
- 每个交易日每个品种最多一次：若当日区间结束后、本根之前已有 K 线收盘突破过（无论多空），
  则不再开仓（无状态判断，重启后依旧正确，也不依赖未来数据）；
- 止损：range_mid = 区间中点；range_opposite = 区间另一侧；
- 止盈：entry ± rr × |entry - sl|；
- 到达 flat_at_et（或持仓跨日）→ ExitSignal。

K 线周期大于开盘区间长度（如 1h/1d）时无法构造区间，策略不产生开仓信号。
"""
from __future__ import annotations

import math
from datetime import date, datetime, time as dtime

from ..market import Candle
from ..types import ExitSignal, ManagedPosition, Signal
from ._util import fnum, valid_candles
from .base import NY, Strategy, ny_time, trading_day

OPEN_T = dtime(9, 30)


def _parse_hhmm(s, default: dtime) -> dtime:
    try:
        hh, mm = str(s).strip().split(":")
        return dtime(int(hh), int(mm))
    except (ValueError, TypeError):
        return default


def _ms(d, t: dtime) -> int:
    return int(datetime.combine(d, t, tzinfo=NY).timestamp() * 1000)


class OrbBreakout(Strategy):
    type = "orb_breakout"

    def __init__(self, name: str, cfg: dict):
        super().__init__(name, cfg)
        p = self.params
        self.range_minutes = max(1, int(fnum(p.get("range_minutes"), 30)))
        self.buffer_pct = fnum(p.get("buffer_pct"), 0.0)
        self.sl_mode = str(p.get("sl", "range_mid"))
        self.rr = fnum(p.get("rr"), 2.0)
        self.flat_at = _parse_hhmm(p.get("flat_at_et", "15:50"), dtime(15, 50))

    def warmup_bars(self) -> int:
        # 窗口需覆盖当日 9:30 到 flat_at 的全部 K 线
        minutes = (self.flat_at.hour * 60 + self.flat_at.minute) - (OPEN_T.hour * 60 + OPEN_T.minute)
        minutes = max(minutes, self.range_minutes)
        bar_min = max(1, self.bar_ms // 60_000)
        return int(math.ceil(minutes / bar_min)) + 2

    def _flat_due(self, pos: ManagedPosition, now_ms: int) -> bool:
        # 跨交易日（含夜盘归属下一交易日）一律平仓
        if trading_day(now_ms) > trading_day(pos.opened_ms):
            return True
        return ny_time(now_ms).time() >= self.flat_at

    def on_bar(self, coin: str, candles: list[Candle], pos: ManagedPosition | None,
               now_ms: int) -> Signal | ExitSignal | None:
        if pos is not None:
            ex = self.time_exit(coin, pos, now_ms)
            if ex:
                return ex
            if self._flat_due(pos, now_ms):
                return ExitSignal(coin, self.name, f"收盘前平仓({self.flat_at.strftime('%H:%M')} ET)")
            return None
        if not candles or not valid_candles(candles):
            return None
        bar_ms = self.bar_ms
        range_ms = self.range_minutes * 60_000
        if bar_ms > range_ms:
            return None
        last = candles[-1]
        # 本根所属交易日（周末 K 线会顺延到下周一，其开盘区间尚未开始 → 自然不产生信号）
        day = date.fromisoformat(trading_day(last.t))
        r_start = _ms(day, OPEN_T)
        r_end = r_start + range_ms
        flat_ms = _ms(day, self.flat_at)
        # 本根必须是区间结束后的 K 线，且收盘时刻不晚于 flat 时间
        if last.t < r_end or last.t + bar_ms > flat_ms:
            return None
        rng = [c for c in candles if r_start <= c.t and c.t + bar_ms <= r_end and c.h > 0 and c.l > 0]
        expected = range_ms // bar_ms
        if not rng or len(rng) < max(1, expected // 2):
            return None
        hi = max(c.h for c in rng)
        lo = min(c.l for c in rng)
        if hi <= 0 or lo <= 0 or hi <= lo:
            return None
        up_lvl = hi * (1 + self.buffer_pct / 100)
        dn_lvl = lo * (1 - self.buffer_pct / 100)
        # 当日已突破过 → 不再开仓
        for c in candles[:-1]:
            if r_end <= c.t < last.t and trading_day(c.t) == day.isoformat() and c.c > 0 and (c.c > up_lvl or c.c < dn_lvl):
                return None
        close = last.c
        mid = (hi + lo) / 2
        if close > up_lvl and self.allowed("long"):
            side, sgn = "long", 1
            sl = lo if self.sl_mode == "range_opposite" else mid
        elif close < dn_lvl and self.allowed("short"):
            side, sgn = "short", -1
            sl = hi if self.sl_mode == "range_opposite" else mid
        else:
            return None
        risk = (close - sl) * sgn
        if risk <= 0 or sl <= 0:
            return None
        tp = close + sgn * self.rr * risk if self.rr > 0 else None
        if tp is not None and tp <= 0:
            tp = None
        return Signal(
            coin=coin, side=side, entry=close, sl=sl, tp=tp, strategy=self.name,
            reason=f"开盘区间{'向上' if side == 'long' else '向下'}突破 [{lo:.4g}, {hi:.4g}]",
            max_hold_ms=max(0, flat_ms - (last.t + bar_ms)) or None,
            meta={"range_high": hi, "range_low": lo, "day": day.isoformat()},
        )
