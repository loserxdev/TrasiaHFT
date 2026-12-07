"""纯 Python 指标实现（无 numpy 依赖），输入为 float 列表，输出等长列表（不足窗口为 None）。"""
from __future__ import annotations

import math
from typing import Sequence

Num = float | None


def ema(xs: Sequence[float], n: int) -> list[Num]:
    out: list[Num] = [None] * len(xs)
    if len(xs) < n:
        return out
    k = 2 / (n + 1)
    val = sum(xs[:n]) / n
    out[n - 1] = val
    for i in range(n, len(xs)):
        val = xs[i] * k + val * (1 - k)
        out[i] = val
    return out


def sma(xs: Sequence[float], n: int) -> list[Num]:
    out: list[Num] = [None] * len(xs)
    s = 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def stdev(xs: Sequence[float], n: int) -> list[Num]:
    out: list[Num] = [None] * len(xs)
    for i in range(n - 1, len(xs)):
        w = xs[i - n + 1 : i + 1]
        m = sum(w) / n
        out[i] = math.sqrt(sum((v - m) ** 2 for v in w) / n)
    return out


def bollinger(xs: Sequence[float], n: int = 20, k: float = 2.0):
    mid = sma(xs, n)
    sd = stdev(xs, n)
    up = [m + k * s if m is not None else None for m, s in zip(mid, sd)]
    lo = [m - k * s if m is not None else None for m, s in zip(mid, sd)]
    return lo, mid, up


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], n: int = 14) -> list[Num]:
    trs = []
    for i in range(len(closes)):
        if i == 0:
            trs.append(highs[i] - lows[i])
        else:
            pc = closes[i - 1]
            trs.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    # Wilder 平滑
    out: list[Num] = [None] * len(closes)
    if len(trs) < n:
        return out
    val = sum(trs[:n]) / n
    out[n - 1] = val
    for i in range(n, len(trs)):
        val = (val * (n - 1) + trs[i]) / n
        out[i] = val
    return out


def rsi(xs: Sequence[float], n: int = 14) -> list[Num]:
    out: list[Num] = [None] * len(xs)
    if len(xs) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = xs[i] - xs[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    out[n] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(xs)):
        d = xs[i] - xs[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def zscore(xs: Sequence[float], n: int) -> list[Num]:
    m = sma(xs, n)
    s = stdev(xs, n)
    return [None if mi is None or not si else (x - mi) / si for x, mi, si in zip(xs, m, s)]
