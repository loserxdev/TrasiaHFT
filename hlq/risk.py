"""风控：仓位计算、极端行情熔断（按美股时段区分阈值）、日内亏损控制、连续错误暂停。

用法（引擎侧）：
    rm = RiskManager(guard_params=settings.get("risk_guard"))
    reason = rm.can_open(state)                                   # halt / 暂停检查
    reason = reason or rm.update_daily(state, equity, acct.risk)  # 日内亏损
    reason = reason or rm.market_guard(asset, recent_prices)      # 极端行情 / 时段
    size, lev = rm.size_signal(sig, equity, asset, acct.risk, strat_lev, positions)  # 失败抛 RiskRejected
    ...
    rm.record_order_result(state, ok)                             # 连续错误计数
"""
from __future__ import annotations

import copy
import logging
import math
import time
from datetime import datetime, timezone

from . import sessions
from .config import RiskConfig, deep_merge
from .market import AssetInfo
from .rounding import round_sz
from .types import ExchangePosition, Signal

log = logging.getLogger("hlq.risk")

MIN_NOTIONAL_USD = 10.0

# 熔断/时段参数（不放在 RiskConfig 中；可由 settings.yaml 的某个字典整体或部分覆盖）
DEFAULT_GUARD_PARAMS: dict = {
    # —— 基础阈值（regular 时段） ——
    "max_spread_bps": 30.0,        # impact_ask/impact_bid 价差上限（相对中间价，bp）
    "max_oracle_dev_bps": 100.0,   # mark 与 oracle 偏离上限（bp）
    "max_1m_move_pct": 1.5,        # 最近 1 分钟内（最高-最低)/最低 上限（%）
    "stale_seconds": 90.0,         # 最新价格时间戳超过该秒数视为陈旧
    "move_window_ms": 60_000,
    # —— 时段覆盖：未写的键继承上面的基础阈值 ——
    # 盘外（pre/post/overnight）流动性差、预言机由盘口定价且单次更新最多变动 1%，阈值更严并缩小仓位；
    # break/closed（每日休市、周末）默认禁止开新仓。
    "sessions": {
        "regular": {"allow_entries": True, "size_multiplier": 1.0},
        "pre": {"allow_entries": True, "size_multiplier": 0.75,
                "max_spread_bps": 25.0, "max_oracle_dev_bps": 80.0, "max_1m_move_pct": 1.0},
        "post": {"allow_entries": True, "size_multiplier": 0.75,
                 "max_spread_bps": 25.0, "max_oracle_dev_bps": 80.0, "max_1m_move_pct": 1.0},
        "overnight": {"allow_entries": True, "size_multiplier": 0.5,
                      "max_spread_bps": 20.0, "max_oracle_dev_bps": 60.0, "max_1m_move_pct": 0.8},
        "break": {"allow_entries": False, "size_multiplier": 0.0},
        "closed": {"allow_entries": False, "size_multiplier": 0.0},
    },
    # —— 仓位计算 ——
    "liq_safety": 0.8,             # 止损距离必须 < 预估强平距离 × 该系数
    "min_notional_buffer": 1.02,   # 名义价值至少 $10 × 该系数（防止滑点后低于 $10 被拒）
    "margin_usage_cap": 0.9,       # 总占用保证金 / 权益 上限
    # —— 连续错误暂停 ——
    "error_threshold": 5,          # 连续 N 次下单错误
    "error_pause_minutes": 15,     # 暂停 M 分钟
}


class RiskRejected(Exception):
    """风控拒绝开仓（异常信息为中文原因）。"""


def _utc_day(ts_ms: int | None = None) -> str:
    t = (ts_ms / 1000) if ts_ms is not None else time.time()
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


class RiskManager:
    def __init__(self, guard_params: dict | None = None):
        self.params = deep_merge(copy.deepcopy(DEFAULT_GUARD_PARAMS), guard_params or {})

    def update_params(self, guard_params: dict | None) -> None:
        """热加载参数。"""
        self.params = deep_merge(copy.deepcopy(DEFAULT_GUARD_PARAMS), guard_params or {})

    # ------------------------------------------------------------------
    # 时段
    # ------------------------------------------------------------------
    def session_params(self, session: str | None = None, now_ms: int | None = None) -> tuple[str, dict]:
        """返回 (时段名, 合并后的阈值字典)。"""
        if session is None:
            session = sessions.session_at(now_ms if now_ms is not None else int(time.time() * 1000))
        base = {k: v for k, v in self.params.items() if k != "sessions"}
        over = (self.params.get("sessions") or {}).get(session) or {}
        merged = {**base, "allow_entries": True, "size_multiplier": 1.0, **over}
        return session, merged

    def size_multiplier(self, session: str | None = None, now_ms: int | None = None) -> float:
        return float(self.session_params(session, now_ms)[1].get("size_multiplier", 1.0))

    # ------------------------------------------------------------------
    # 仓位计算
    # ------------------------------------------------------------------
    @staticmethod
    def maintenance_rate(asset: AssetInfo) -> float:
        """维持保证金率 ≈ 1 / (2 × 资产最大杠杆)（Hyperliquid：维持保证金为最大杠杆下初始保证金的一半）。"""
        return 1.0 / (2.0 * max(1, int(asset.max_leverage or 1)))

    @classmethod
    def est_liq_distance_frac(cls, leverage: float, asset: AssetInfo, is_long: bool) -> float:
        """按逐仓估算强平距离（占入场价比例）。全仓时实际强平更远，此估算偏保守。"""
        mmr = cls.maintenance_rate(asset)
        im = 1.0 / max(leverage, 1e-9)
        if im <= mmr:
            return 0.0
        return (im - mmr) / (1 - mmr) if is_long else (im - mmr) / (1 + mmr)

    def size_signal(self, signal: Signal, equity: float, asset: AssetInfo, risk: RiskConfig,
                    strategy_leverage: int | float | None, open_positions: dict[str, ExchangePosition],
                    *, session: str | None = None, now_ms: int | None = None) -> tuple[float, int]:
        """计算下单数量与杠杆，返回 (size, leverage)；不满足条件抛 RiskRejected（中文原因）。

        数量 = 权益 × risk_per_trade_pct% / |entry - sl| × 时段仓位系数，
        再受单品种名义上限、总敞口倍数、保证金占用、持仓数上限约束；最小 $10 名义；按 szDecimals 向下取整。
        杠杆 = min(策略杠杆, 账户 max_leverage, 资产 max_leverage)，若止损不在预估强平价之前则逐级降杠杆，
        降到 1 倍仍不满足则拒绝。
        """
        p = self.params
        coin = signal.coin
        is_long = signal.side == "long"
        entry = float(signal.entry or 0)
        if entry <= 0:
            raise RiskRejected(f"{coin}: 入场参考价无效（{signal.entry}）")
        if equity is None or equity <= 0:
            raise RiskRejected(f"{coin}: 账户权益为 {equity}，无法开仓")
        if signal.sl is None or signal.sl <= 0:
            raise RiskRejected(f"{coin}: 没有止损价，禁止开仓")
        if is_long and signal.sl >= entry:
            raise RiskRejected(f"{coin}: 多单止损 {signal.sl} 必须低于入场价 {entry}")
        if (not is_long) and signal.sl <= entry:
            raise RiskRejected(f"{coin}: 空单止损 {signal.sl} 必须高于入场价 {entry}")
        if signal.tp is not None and ((is_long and signal.tp <= entry) or ((not is_long) and signal.tp >= entry)):
            raise RiskRejected(f"{coin}: 止盈价 {signal.tp} 方向错误（入场 {entry}）")
        if coin in open_positions and abs(open_positions[coin].szi) > 0:
            raise RiskRejected(f"{coin}: 已有持仓，不重复开仓")
        n_open = sum(1 for x in open_positions.values() if abs(x.szi) > 0)
        if n_open >= int(risk.max_positions):
            raise RiskRejected(f"{coin}: 持仓数已达上限 {risk.max_positions}")

        sess, sp = self.session_params(session, now_ms)
        mult = float(sp.get("size_multiplier", 1.0))
        if not sp.get("allow_entries", True) or mult <= 0:
            raise RiskRejected(f"{coin}: 当前时段（{sess}）禁止开新仓")

        # —— 杠杆 + 强平距离检查 ——
        lev_cap = int(min(int(strategy_leverage or 1), int(risk.max_leverage), int(asset.max_leverage or 1)))
        lev_cap = max(lev_cap, 1)
        sl_frac = abs(entry - signal.sl) / entry
        lev = lev_cap
        safety = float(p.get("liq_safety", 0.8))
        while lev >= 1:
            if sl_frac < self.est_liq_distance_frac(lev, asset, is_long) * safety:
                break
            lev -= 1
        if lev < 1:
            raise RiskRejected(f"{coin}: 止损距离 {sl_frac * 100:.2f}% 超出 1 倍杠杆下的预估强平距离，拒绝开仓")
        if lev < lev_cap:
            log.info("%s: 止损距离 %.2f%% 过大，杠杆由 %d 降为 %d 以保证止损先于强平", coin, sl_frac * 100, lev_cap, lev)

        # —— 风险预算数量 ——
        risk_usd = equity * float(risk.risk_per_trade_pct) / 100.0 * mult
        qty = risk_usd / abs(entry - signal.sl)
        notional = qty * entry
        limits = [("风险预算", notional)]

        limits.append(("单品种名义上限", float(risk.max_notional_per_symbol_usd)))
        gross_now = sum(abs(x.szi) * float(x.entry_px or 0) for x in open_positions.values())
        gross_room = float(risk.max_gross_exposure_x) * equity - gross_now
        limits.append(("总敞口上限", gross_room))
        margin_now = sum(float(x.margin_used or 0) for x in open_positions.values())
        margin_room = float(p.get("margin_usage_cap", 0.9)) * equity - margin_now
        limits.append(("可用保证金", margin_room * lev))

        name, final_notional = min(limits, key=lambda kv: kv[1])
        min_ntl = MIN_NOTIONAL_USD * float(p.get("min_notional_buffer", 1.02))
        if final_notional < min_ntl:
            raise RiskRejected(f"{coin}: 受{name}限制，可开名义价值 ${max(final_notional, 0):.2f} 低于最小 ${min_ntl:.2f}")
        size = round_sz(final_notional / entry, asset.sz_decimals)
        if size <= 0 or size * entry < min_ntl:
            raise RiskRejected(f"{coin}: 按精度取整后数量 {size}（名义 ${size * entry:.2f}）低于最小 ${min_ntl:.2f}")
        if name != "风险预算":
            log.info("%s: 仓位受%s限制，名义 $%.2f（风险预算 $%.2f）", coin, name, final_notional, notional)
        return size, int(lev)

    # ------------------------------------------------------------------
    # 极端行情熔断
    # ------------------------------------------------------------------
    def market_guard(self, asset: AssetInfo, recent_prices, now_ms: int | None = None,
                     session: str | None = None) -> str | None:
        """检查是否允许开新仓：返回 None = 允许；否则返回中文原因。

        recent_prices: [(ts_ms, px), ...]（推荐，可检查陈旧度与 1 分钟波动），也可是纯价格列表（视为最近 1 分钟）。
        """
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        sess, sp = self.session_params(session, now)
        coin = asset.coin
        if not sp.get("allow_entries", True):
            return f"{coin}: 当前时段（{sess}）禁止开新仓"

        # 价差
        ib, ia = float(asset.impact_bid or 0), float(asset.impact_ask or 0)
        if ib > 0 and ia > 0:
            mid = (ib + ia) / 2
            spread_bps = (ia - ib) / mid * 1e4
            if spread_bps > float(sp["max_spread_bps"]):
                return f"{coin}: 冲击价差 {spread_bps:.1f}bp 超过阈值 {sp['max_spread_bps']}bp（{sess}），盘口流动性不足"
        # mark / oracle 偏离
        mark, oracle = float(asset.mark or 0), float(asset.oracle or 0)
        if mark > 0 and oracle > 0:
            dev = abs(mark - oracle) / oracle * 1e4
            if dev > float(sp["max_oracle_dev_bps"]):
                return f"{coin}: 标记价与预言机价偏离 {dev:.1f}bp 超过阈值 {sp['max_oracle_dev_bps']}bp（{sess}）"

        pts: list[tuple[int | None, float]] = []
        for x in recent_prices or []:
            if isinstance(x, (tuple, list)) and len(x) >= 2:
                pts.append((int(x[0]), float(x[1])))
            elif isinstance(x, dict):
                pts.append((int(x.get("ts") or x.get("t") or 0) or None, float(x.get("px") or x.get("p"))))
            else:
                pts.append((None, float(x)))
        if not pts:
            return f"{coin}: 没有最近价格数据，禁止开仓"
        ts_known = [t for t, _ in pts if t]
        if ts_known:
            age = (now - max(ts_known)) / 1000
            if age > float(sp["stale_seconds"]):
                return f"{coin}: 价格数据已陈旧 {age:.0f} 秒（阈值 {sp['stale_seconds']} 秒）"
            window = [px for t, px in pts if t and now - t <= int(sp.get("move_window_ms", 60_000))]
        else:
            window = [px for _, px in pts]
        window = [px for px in window if px and px > 0 and math.isfinite(px)]
        if len(window) >= 2:
            lo, hi = min(window), max(window)
            move = (hi - lo) / lo * 100
            if move > float(sp["max_1m_move_pct"]):
                return f"{coin}: 1 分钟内波动 {move:.2f}% 超过阈值 {sp['max_1m_move_pct']}%（{sess}），疑似极端行情"
        return None

    # ------------------------------------------------------------------
    # 日内亏损 / halt / 连续错误
    # ------------------------------------------------------------------
    DAILY_HALT_PREFIX = "日内亏损"

    def update_daily(self, state, equity: float, risk: RiskConfig, now_ms: int | None = None) -> str | None:
        """记录每日（UTC）起始权益；亏损超过 daily_loss_limit_pct 则 halt 并返回原因，否则返回 None。

        新的一天会自动解除上一日因日内亏损触发的 halt（其他原因的 halt 需人工解除）。
        """
        day = _utc_day(now_ms)
        changed = False
        with state.lock:
            if state.day != day or not state.day_start_equity:
                state.day = day
                state.day_start_equity = float(equity) if equity and equity > 0 else None
                if state.halted and (state.halt_reason or "").startswith(self.DAILY_HALT_PREFIX):
                    state.halted = False
                    state.halt_reason = None
                    log.info("账户 %s 新交易日（UTC %s），解除日内亏损停止", state.account, day)
                changed = True
            start = state.day_start_equity
        if changed:
            state.save()
        if not start or equity is None:
            return None
        loss_pct = (start - equity) / start * 100
        if loss_pct >= float(risk.daily_loss_limit_pct):
            reason = (f"{self.DAILY_HALT_PREFIX} {loss_pct:.2f}% 超过上限 {risk.daily_loss_limit_pct}%"
                      f"（起始 {start:.2f} → 当前 {equity:.2f}）")
            state.halt(reason)
            return reason
        return None

    def record_order_result(self, state, ok: bool, now_ms: int | None = None) -> str | None:
        """记录下单结果：连续错误达到阈值 → 暂停该账户 M 分钟，返回暂停原因。"""
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with state.lock:
            if ok:
                if state.error_count:
                    state.error_count = 0
                    state.save()
                return None
            state.error_count += 1
            n = state.error_count
            thr = int(self.params.get("error_threshold", 5))
            if n >= thr:
                mins = float(self.params.get("error_pause_minutes", 15))
                state.paused_until_ms = now + int(mins * 60_000)
                state.error_count = 0
                state.save()
                reason = f"连续 {n} 次下单错误，暂停开仓 {mins:g} 分钟"
                log.warning("账户 %s %s", state.account, reason)
                return reason
            state.save()
        return None

    def can_open(self, state, now_ms: int | None = None) -> str | None:
        """是否允许开新仓：None = 允许；否则中文原因。"""
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        with state.lock:
            if state.halted:
                return f"账户已停止开新仓：{state.halt_reason or '未知原因'}"
            if state.paused_until_ms and now < state.paused_until_ms:
                left = (state.paused_until_ms - now) / 60_000
                return f"账户因连续下单错误暂停中，剩余 {left:.1f} 分钟"
        return None
