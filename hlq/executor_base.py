"""执行器接口（接口契约）。LiveExecutor（真实下单）与 PaperExecutor（模拟盘）都实现它。

约定：
- 所有方法不得抛出网络异常到引擎；失败返回 OrderResult(ok=False, error=...) 或抛 ExecutorUnavailable。
- open_position 必须做到"有仓必有止损"：入场成交后立刻挂交易所原生 SL（以及 TP）触发单；
  若止损挂单失败，必须立即市价平掉刚开的仓位并返回 ok=False。
- 所有下单使用 cloid，网络超时后先按 cloid 查询订单状态再决定是否重试（幂等，防重复开仓）。
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from .types import ExchangePosition, OrderResult


class ExecutorUnavailable(Exception):
    """交易所/网络暂时不可用（引擎应暂停开新仓、进入降级模式并稍后重试）。"""


class BaseExecutor(ABC):
    name: str
    dry_run: bool

    @abstractmethod
    def equity(self) -> float:
        """账户权益（USD）。"""

    @abstractmethod
    def positions(self) -> dict[str, ExchangePosition]:
        """所有相关 dex 的当前仓位，key = coin（如 xyz:NVDA）。"""

    @abstractmethod
    def open_orders(self) -> list[dict]:
        """当前挂单（含触发单），每项至少包含 coin, oid, side, sz, isTrigger, triggerPx, orderType, reduceOnly。"""

    @abstractmethod
    def open_position(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None,
                      leverage: int) -> OrderResult:
        """设置杠杆(逐仓/全仓按品种限制) → IOC 市价入场 → 挂 SL/TP（positionTpsl, reduceOnly）。"""

    @abstractmethod
    def close_position(self, coin: str, size: float | None = None, reason: str = "") -> OrderResult:
        """reduceOnly IOC 市价平仓（size=None 全平），并撤销该品种剩余 TP/SL 触发单。"""

    @abstractmethod
    def replace_stop(self, coin: str, is_long: bool, size: float, new_sl: float,
                     old_oid: int | None) -> OrderResult:
        """移动止损：先挂新 SL，成功后再撤旧 SL（任何时刻至少有一张止损单）。"""

    @abstractmethod
    def ensure_protection(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None) -> OrderResult:
        """检查该仓位是否有 SL 触发单（数量覆盖仓位），没有则补挂。重启对账时使用。"""

    @abstractmethod
    def cancel_all(self, coin: str | None = None) -> None:
        """撤销挂单（coin=None 全部）。"""

    def on_price(self, coin: str, px: float, ts_ms: int) -> list[dict]:
        """实时价格回调。PaperExecutor 用来撮合 TP/SL 触发，返回触发事件列表；LiveExecutor 无需实现。"""
        return []
