"""手续费模型 + 费用感知的止盈止损调整。

一、HIP-3 永续手续费（docs: Trading > Fees）
  用户基础费率 base（按 14 日成交量分档，再扣质押/推荐折扣；实盘可用 info.userFees 的 userCrossRate/userAddRate）
  部署方费用比例 s = deployerFeeScale：
     s <= 1 : 全部费用 = base × (1 + s)
     s >  1 : 协议费也提升到与部署方相同 → 全部费用 = base × 2s
  growth mode 开启：全部费用再 × 0.1（降低 ≥90%）
  例：base taker 0.045%、s = 1、growth → 0.009%/边；未开 growth（如 MSTR）→ 0.09%/边，差 10 倍。

二、费用感知的止盈止损（apply_fee_aware）
  单位往返成本 cost = entry × (2×taker + 2×滑点 + 预估资金费)
  1) 仓位按“止损距离 + 往返成本”计算风险，止损出局的实际亏损 ≈ 风险预算（含手续费）
  2) 止盈距离扩大，保证扣费后的净盈亏比 >= 策略目标 RR：
        tp_dist_净 = RR × (sl_dist + cost)  →  tp_dist = tp_dist_净 + cost
  3) 毛利空间 < min_edge_x × cost 的信号直接丢弃（避免给交易所打工）
  4) 保本止损价 = entry ± cost（真正的保本，而不是 entry）
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from .market import AssetInfo
from .types import Signal

log = logging.getLogger("hlq.fees")


@dataclass
class FeeModel:
    base_taker: float = 0.00045     # 小数，0.00045 = 0.045%
    base_maker: float = 0.00015
    slippage_bps: float = 3.0       # 单边滑点估计（bps），非常规时段按 session_slippage_x 放大
    session_slippage_x: dict | None = None

    @classmethod
    def from_costs(cls, costs: dict) -> "FeeModel":
        return cls(
            base_taker=float(costs.get("base_taker_rate", 0.00045)),
            base_maker=float(costs.get("base_maker_rate", 0.00015)),
            slippage_bps=float(costs.get("slippage_bps", 3)),
            session_slippage_x=costs.get("session_slippage_x")
            or {"regular": 1.0, "pre": 2.0, "post": 2.0, "overnight": 3.0, "break": 5.0, "closed": 5.0},
        )

    def update_from_user_fees(self, user_fees: dict) -> None:
        """用 info.userFees 返回的实际费率覆盖（已包含分档/质押/推荐折扣）。"""
        try:
            self.base_taker = float(user_fees["userCrossRate"])
            self.base_maker = float(user_fees["userAddRate"])
        except (KeyError, TypeError, ValueError) as e:
            log.warning("解析 userFees 失败，继续使用配置费率: %s", e)

    @staticmethod
    def _multiplier(asset: AssetInfo | None) -> float:
        if asset is None or asset.dex_index == 0:
            return 1.0
        s = max(asset.deployer_fee_scale, 0.0)
        m = (1 + s) if s <= 1 else 2 * s
        if asset.growth_mode:
            m *= 0.1
        return m

    def taker_rate(self, asset: AssetInfo | None) -> float:
        return self.base_taker * self._multiplier(asset)

    def maker_rate(self, asset: AssetInfo | None) -> float:
        return self.base_maker * self._multiplier(asset)

    def slippage_rate(self, session: str | None = None) -> float:
        x = (self.session_slippage_x or {}).get(session or "regular", 1.0)
        return self.slippage_bps * x / 1e4

    def round_trip_rate(self, asset: AssetInfo | None, session: str | None = None,
                        funding_hourly: float = 0.0, hold_hours: float = 0.0) -> float:
        """往返成本占名义价值比例：2×taker + 2×滑点 + |资金费|×持仓小时。"""
        return 2 * self.taker_rate(asset) + 2 * self.slippage_rate(session) + abs(funding_hourly) * hold_hours


@dataclass
class FeeAwareConfig:
    enabled: bool = True
    target_rr: float | None = None   # None = 保持策略原始 RR（按净值重算）
    min_edge_x: float = 3.0          # 毛止盈距离至少为往返成本的 N 倍
    min_rr_net: float = 1.0          # 扣费后净 RR 最低要求
    expected_hold_hours: float = 4.0  # 估算资金费用的持仓时长

    @classmethod
    def from_dict(cls, d: dict | None) -> "FeeAwareConfig":
        d = d or {}
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def apply_fee_aware(sig: Signal, fees: FeeModel, asset: AssetInfo | None, cfg: FeeAwareConfig,
                    session: str | None = None) -> tuple[Signal | None, str]:
    """返回 (调整后的信号 或 None, 中文说明)。调整后的 signal.meta 写入费用明细供风控/日志使用。"""
    if not cfg.enabled:
        return sig, "费用调整未启用"
    e = sig.entry
    if e <= 0 or sig.sl <= 0:
        return None, "价格无效"
    sl_dist = abs(e - sig.sl)
    if sl_dist <= 0:
        return None, "止损距离为 0"
    funding = asset.funding if asset else 0.0
    cost_rate = fees.round_trip_rate(asset, session, funding, cfg.expected_hold_hours)
    cost = e * cost_rate
    sign = 1 if sig.side == "long" else -1

    # 目标净 RR：显式配置优先，否则沿用策略给出的毛 RR
    if sig.tp is not None:
        gross_rr = abs(sig.tp - e) / sl_dist
    else:
        gross_rr = None
    rr = cfg.target_rr if cfg.target_rr else gross_rr

    new_tp = sig.tp
    if rr is not None:
        tp_dist = rr * (sl_dist + cost) + cost
        new_tp = e + sign * tp_dist
        if new_tp <= 0:
            return None, "止盈价无效"
        net_rr = (tp_dist - cost) / (sl_dist + cost)
        if net_rr < cfg.min_rr_net:
            return None, f"扣费后净盈亏比 {net_rr:.2f} < {cfg.min_rr_net}"
        if tp_dist < cfg.min_edge_x * cost:
            return None, f"止盈空间 {tp_dist / e * 1e4:.1f}bp 不足往返成本 {cost_rate * 1e4:.1f}bp 的 {cfg.min_edge_x} 倍"
    elif sl_dist < cost:
        return None, f"止损距离 {sl_dist / e * 1e4:.1f}bp 小于往返成本 {cost_rate * 1e4:.1f}bp"

    meta = dict(sig.meta)
    meta.update({
        "cost_rate": cost_rate,
        "cost_per_unit": cost,
        "risk_per_unit_net": sl_dist + cost,        # 风控按此计算仓位
        "breakeven_px": e + sign * cost,            # 真正保本价
        "taker_rate": fees.taker_rate(asset),
        "orig_tp": sig.tp,
    })
    out = replace(sig, tp=new_tp, meta=meta)
    msg = (f"往返成本 {cost_rate * 1e4:.1f}bp（taker {fees.taker_rate(asset) * 1e4:.2f}bp/边）"
           f"，止盈 {sig.tp if sig.tp is None else round(sig.tp, 6)} → {None if new_tp is None else round(new_tp, 6)}")
    return out, msg
