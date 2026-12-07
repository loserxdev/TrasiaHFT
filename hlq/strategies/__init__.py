"""策略注册表：按配置 type 构造策略实例。"""
from __future__ import annotations

from .base import PairStrategy, Strategy
from .cross_dex_arb import CrossDexArb
from .mean_revert import MeanRevert
from .orb_breakout import OrbBreakout
from .trend_ema import TrendEMA
from .trend_structure import TrendStructure

STRATEGY_CLASSES: dict[str, type] = {
    "trend_structure": TrendStructure,
    "trend_ema": TrendEMA,
    "mean_revert": MeanRevert,
    "orb_breakout": OrbBreakout,
    "cross_dex_arb": CrossDexArb,
}


def build_strategy(name: str, cfg: dict) -> Strategy | PairStrategy:
    """按 cfg["type"] 构造策略；未知类型抛 ValueError。"""
    t = (cfg or {}).get("type")
    cls = STRATEGY_CLASSES.get(t)
    if cls is None:
        raise ValueError(f"未知策略类型 {t!r}（策略 {name}），可选: {sorted(STRATEGY_CLASSES)}")
    return cls(name, cfg)


__all__ = ["Strategy", "PairStrategy", "TrendStructure", "TrendEMA", "MeanRevert", "OrbBreakout", "CrossDexArb",
           "STRATEGY_CLASSES", "build_strategy"]
