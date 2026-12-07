"""价格/数量精度（见 docs: Tick and lot size）。

- 价格：最多 5 位有效数字，且小数位 <= MAX_DECIMALS - szDecimals（永续 6，现货 8）；整数价格总是合法。
- 数量：按 szDecimals 截断。
"""
from __future__ import annotations

import math

PERP_MAX_DECIMALS = 6


def round_px(px: float, sz_decimals: int, is_spot: bool = False) -> float:
    if px <= 0:
        raise ValueError("price must be positive")
    max_dec = (8 if is_spot else PERP_MAX_DECIMALS) - sz_decimals
    if px >= 100000:  # 5 位有效数字会变成整数，直接取整（整数价格总是合法）
        return float(round(px))
    return round(float(f"{px:.5g}"), max(max_dec, 0))


def round_sz(sz: float, sz_decimals: int) -> float:
    """向下截断，避免超出风控预算。"""
    q = 10 ** sz_decimals
    return math.floor(abs(sz) * q + 1e-9) / q


def tick_size(px: float, sz_decimals: int) -> float:
    """当前价格附近的最小价格变动（用于让触发价偏离入场价至少 1 tick）。"""
    max_dec = PERP_MAX_DECIMALS - sz_decimals
    if px <= 0:
        return 10 ** -max_dec
    sig_tick = 10 ** (math.floor(math.log10(px)) - 4)
    return max(sig_tick, 10 ** -max_dec)


def fmt(x: float) -> str:
    """去掉尾随 0（签名要求）。"""
    s = f"{x:.10f}".rstrip("0").rstrip(".")
    return s if s else "0"
