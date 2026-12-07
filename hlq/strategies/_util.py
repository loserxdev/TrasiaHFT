"""策略内部共用的小工具（非接口契约）。"""
from __future__ import annotations

import math

from ..market import Candle


def fnum(x, default: float = 0.0) -> float:
    """安全转 float：None / 非数字 / NaN / inf 返回 default。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return v


def valid_candles(candles: list[Candle]) -> bool:
    """最新一根 K 线价格是否有效（> 0）。"""
    if not candles:
        return False
    c = candles[-1]
    return c.c > 0 and c.h > 0 and c.l > 0


def ok(x) -> bool:
    """指标值是否可用（非 None、非 NaN、有限）。"""
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)
