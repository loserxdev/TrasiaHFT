"""市场结构识别：波段高低点、日线多空、趋势线、长周期区间、超买超卖（统计定义）。

所有函数都是"时点正确"（point-in-time）的：第 t 根只使用 t 及之前已经确认的信息，
波段点需要右侧 k 根 K 线确认，因此在第 i+k 根才"被看见"。

定义
1. 波段高点（swing high）：high[i] 是 [i-k, i+k] 窗口内最高价；波段低点同理。
2. 日线多空（regime）：最近两个已确认波段高点、低点
      高点抬高 且 低点抬高 → 多头 (+1)
      高点降低 且 低点降低 → 空头 (-1)
      其他 → 震荡 (0)
3. 趋势线：多头用最近两个"抬高的"波段低点连线（对数价格），空头用最近两个"降低的"波段高点连线，向右外推。
4. 长周期区间：过去 N 根日线的最高价/最低价（默认取可用数据，最多 250 根 ≈ 1 年），
      位置 pos = (close - 最低) / (最高 - 最低)，0 = 长周期最低点，1 = 长周期最高点。
5. 超买超卖（统计定义，替代 RSI 30/70 这类固定阈值）：
      z_t = ln(C_t / C_{t-k}) / (σ × √k)，σ 为过去 W 根 1-bar 对数收益率标准差
      再取 z_t 在该品种自身过去 W 个值中的百分位 → 百分位 <= p 为超卖，>= 1-p 为超买。
   阈值是"相对该品种自身历史分布"的，不同波动率的股票自动适配。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from .market import Candle


@dataclass
class Pivot:
    idx: int          # 波段点所在 K 线下标
    px: float
    kind: str         # "H" | "L"
    confirmed_at: int  # 被确认（可见）的下标 = idx + k


def find_pivots(candles: Sequence[Candle], k: int) -> list[Pivot]:
    """返回所有已确认的波段点（按 idx 升序）。相等极值取最先出现的。"""
    out: list[Pivot] = []
    n = len(candles)
    for i in range(k, n - k):
        h = candles[i].h
        l = candles[i].l
        win = candles[i - k: i + k + 1]
        if h >= max(c.h for c in win) and all(c.h < h for c in candles[i - k: i]):
            out.append(Pivot(i, h, "H", i + k))
        if l <= min(c.l for c in win) and all(c.l > l for c in candles[i - k: i]):
            out.append(Pivot(i, l, "L", i + k))
    out.sort(key=lambda p: p.idx)
    return out


def last_pivots(pivots: list[Pivot], kind: str, n: int = 2) -> list[Pivot]:
    sel = [p for p in pivots if p.kind == kind]
    return sel[-n:]


def regime(pivots: list[Pivot]) -> int:
    """+1 多头 / -1 空头 / 0 震荡。"""
    hs = last_pivots(pivots, "H")
    ls = last_pivots(pivots, "L")
    if len(hs) < 2 or len(ls) < 2:
        return 0
    hh = hs[1].px > hs[0].px
    hl = ls[1].px > ls[0].px
    lh = hs[1].px < hs[0].px
    ll = ls[1].px < ls[0].px
    if hh and hl:
        return 1
    if lh and ll:
        return -1
    return 0


@dataclass
class TrendLine:
    i1: int
    p1: float
    i2: int
    p2: float
    kind: str   # "up"（支撑）| "down"（压力）

    def value_at(self, i: float) -> float:
        """对数价格线性外推。"""
        if self.i2 == self.i1:
            return self.p2
        a = (math.log(self.p2) - math.log(self.p1)) / (self.i2 - self.i1)
        return math.exp(math.log(self.p2) + a * (i - self.i2))

    @property
    def slope_per_bar(self) -> float:
        """每根 K 线的对数斜率。"""
        if self.i2 == self.i1:
            return 0.0
        return (math.log(self.p2) - math.log(self.p1)) / (self.i2 - self.i1)


def trendline(pivots: list[Pivot], kind: str) -> TrendLine | None:
    """up：最近两个抬高的波段低点；down：最近两个降低的波段高点。"""
    if kind == "up":
        ls = last_pivots(pivots, "L")
        if len(ls) == 2 and ls[1].px > ls[0].px:
            return TrendLine(ls[0].idx, ls[0].px, ls[1].idx, ls[1].px, "up")
    else:
        hs = last_pivots(pivots, "H")
        if len(hs) == 2 and hs[1].px < hs[0].px:
            return TrendLine(hs[0].idx, hs[0].px, hs[1].idx, hs[1].px, "down")
    return None


def long_cycle_range(candles: Sequence[Candle], n: int = 250) -> tuple[float, float, float]:
    """返回 (长周期最低, 长周期最高, 当前位置 0~1)。"""
    w = candles[-n:]
    if not w:
        return 0.0, 0.0, 0.5
    lo = min(c.l for c in w)
    hi = max(c.h for c in w)
    pos = (w[-1].c - lo) / (hi - lo) if hi > lo else 0.5
    return lo, hi, pos


def obos_percentile(closes: Sequence[float], k: int, window: int) -> float | None:
    """当前 k-bar 标准化收益在自身过去 window 个值中的百分位（0~1）。数据不足返回 None。"""
    n = len(closes)
    need = window + k + 2
    if n < need or any(c <= 0 for c in closes[-need:]):
        return None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(n - need + 1, n)]
    # σ 用最近 window 根 1-bar 收益
    w = rets[-window:]
    m = sum(w) / len(w)
    sd = math.sqrt(sum((x - m) ** 2 for x in w) / len(w))
    if sd <= 0:
        return None
    norm = sd * math.sqrt(k)
    zs = []
    for j in range(n - window, n):
        zs.append(math.log(closes[j] / closes[j - k]) / norm)
    cur = zs[-1]
    below = sum(1 for z in zs[:-1] if z < cur)
    return below / (len(zs) - 1)


def resample_daily(candles: Sequence[Candle], day_ms: int = 86_400_000) -> list[Candle]:
    """把日内 K 线按 UTC 日聚合为日线（与交易所 1d K 线口径一致）。最后一根可能未走完。"""
    out: list[Candle] = []
    cur_day = None
    for c in candles:
        d = c.t // day_ms
        if d != cur_day:
            out.append(Candle(d * day_ms, c.o, c.h, c.l, c.c, c.v))
            cur_day = d
        else:
            last = out[-1]
            out[-1] = Candle(last.t, last.o, max(last.h, c.h), min(last.l, c.l), c.c, last.v + c.v)
    return out


def atr_last(candles: Sequence[Candle], n: int = 14) -> float | None:
    if len(candles) < n + 1:
        return None
    trs = []
    for i in range(len(candles) - n, len(candles)):
        c, pc = candles[i], candles[i - 1].c
        trs.append(max(c.h - c.l, abs(c.h - pc), abs(c.l - pc)))
    return sum(trs) / n
