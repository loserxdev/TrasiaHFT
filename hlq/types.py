"""模块间共享的数据结构（接口契约）。策略 / 回测 / 执行 / 引擎都依赖这里，修改需谨慎。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

Side = Literal["long", "short"]


@dataclass
class Signal:
    """单品种开仓信号。价格单位均为该品种报价（USD）。"""
    coin: str
    side: Side
    entry: float                 # 参考入场价（信号 K 线收盘价）
    sl: float                    # 止损价（必填：没有止损不允许开仓）
    tp: float | None             # 止盈价（None = 只靠离场信号/移动止损）
    strategy: str
    reason: str = ""
    trail_dist: float | None = None   # 移动止损距离（价格单位）；浮盈达到 1R 后激活
    max_hold_ms: int | None = None    # 最长持仓时间
    meta: dict = field(default_factory=dict)

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.sl)


@dataclass
class ExitSignal:
    """策略主动平仓（时间止损、反向信号、收盘前平仓等）。"""
    coin: str
    strategy: str
    reason: str


@dataclass
class StopUpdate:
    """策略驱动的结构性移动止损（例如移到最近抬高的波段低点下方）。
    执行层/回测只接受"朝有利方向"的移动（多头只上移、空头只下移），否则忽略。"""
    coin: str
    strategy: str
    new_sl: float
    reason: str = ""


@dataclass
class PairSignal:
    """跨 DEX 价差套利信号：一条腿做多，一条腿做空。"""
    strategy: str
    ticker: str
    action: Literal["open", "close"]
    long_coin: str | None = None
    short_coin: str | None = None
    notional_usd: float = 0.0
    spread_bps: float = 0.0
    pair_id: str | None = None   # close 时必填
    reason: str = ""


@dataclass
class ManagedPosition:
    """本地托管的仓位记录（持久化到 state/<account>.json，用于重启后恢复）。

    交易所仓位是"真相"，这里记录策略归属、止盈止损、移动止损进度等元数据。
    """
    coin: str
    side: Side
    size: float
    entry_px: float
    sl: float
    tp: float | None
    strategy: str
    opened_ms: int
    trail_dist: float | None = None
    max_hold_ms: int | None = None
    best_px: float | None = None      # 持仓期间最有利价格（移动止损用）
    initial_risk: float | None = None  # |entry - 初始 sl|
    sl_oid: int | None = None
    tp_oid: int | None = None
    pair_id: str | None = None
    leverage: int | None = None
    meta: dict = field(default_factory=dict)

    @property
    def is_long(self) -> bool:
        return self.side == "long"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ManagedPosition":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class ExchangePosition:
    """交易所侧仓位快照（clearinghouseState.assetPositions）。"""
    coin: str
    szi: float                    # 正 = 多，负 = 空
    entry_px: float
    unrealized_pnl: float = 0.0
    liquidation_px: float | None = None
    leverage: int | None = None
    margin_used: float = 0.0

    @property
    def side(self) -> Side:
        return "long" if self.szi > 0 else "short"


@dataclass
class OrderResult:
    ok: bool
    filled_sz: float = 0.0
    avg_px: float = 0.0
    oid: int | None = None
    sl_oid: int | None = None
    tp_oid: int | None = None
    error: str | None = None
    raw: object = None


@dataclass
class TradeRecord:
    """成交/平仓日志（回测与实盘共用）。"""
    account: str
    strategy: str
    coin: str
    side: Side
    size: float
    entry_px: float
    exit_px: float
    opened_ms: int
    closed_ms: int
    pnl: float
    fees: float
    reason: str
    pair_id: str | None = None
