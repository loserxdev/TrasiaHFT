"""交易引擎：多账户 AccountRunner + 主循环 Engine（热加载、容灾、KILL 开关、心跳文件）。

线程模型：
- 主线程：Engine 主循环（配置热加载 / 行情刷新 / K 线同步 / 策略分发 / 账户管理 / 心跳）。
- hlq-feed：WebSocket 接收线程，只更新价格并把最新价放入合并队列（绝不阻塞在网络下单上）。
- hlq-ticks：实时价处理线程，调用各账户 on_tick（模拟盘撮合 TP/SL、软件移动止损）。
- hlq-api：控制 API（ThreadingHTTPServer）。
每个 AccountRunner 有自己的 RLock，主循环 / 实时价线程 / API 线程对同一账户的操作串行化。
"""
from __future__ import annotations

import json
import logging
import os
import random
import signal
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import yaml

from . import sessions, timeutil
from .config import ROOT, AccountConfig, ConfigStore
from .executor_base import ExecutorUnavailable
from .fees import FeeAwareConfig, FeeModel, apply_fee_aware
from .feed import PriceFeed, ws_url_from_api
from .market import INTERVAL_MS, CandleStore, InfoClient, MarketData
from .risk import RiskManager, RiskRejected
from .rounding import round_sz
from .state import AccountState, LockHeld, acquire_lock, atomic_write_json, reconcile, release_lock
from .ledger import Ledger
from .types import ExitSignal, ManagedPosition, PairSignal, Signal, StopUpdate, TradeRecord
from .universe import UniverseManager

log = logging.getLogger("hlq.engine")

TRAIL_MIN_CHANGE = 0.001        # 移动止损变化超过 0.1% 才改单
TRAIL_THROTTLE_S = 5.0          # 同一品种两次改单最小间隔
PAIR_LEG_SL_PCT = 5.0           # 配对腿的灾难止损（价差止损由策略软件执行）
MANUAL = "manual"


def now_ms() -> int:
    return int(time.time() * 1000)


class AccountLog(logging.LoggerAdapter):
    """在日志记录里注入账户名（格式化字段 %(account)s）。"""

    def process(self, msg, kwargs):
        kwargs.setdefault("extra", {})["account"] = self.extra["account"]
        return msg, kwargs


def _side_cn(is_long: bool) -> str:
    return "多" if is_long else "空"


# ===========================================================================
# AccountRunner
# ===========================================================================
class AccountRunner:
    """单个账户的运行实例。engine 需提供：market, um, cfg, state_dir, costs, killed, feed_ok(),
    recent_prices(coin), perp_dexs(), universe_list()。"""

    def __init__(self, acct: AccountConfig, engine, strategy_cfgs: dict | None = None):
        self.acct = acct
        self.name = acct.name
        self.engine = engine
        self.log = AccountLog(logging.getLogger("hlq.account"), {"account": acct.name})
        self.lock = threading.RLock()
        self.state = AccountState(acct.name, engine.state_dir)
        self.risk = RiskManager(engine.cfg.settings.get("risk_guard"))
        self.ledger = Ledger(acct.name, engine.state_dir, acct.dry_run)
        self.fees = FeeModel.from_costs(engine.costs)
        self.executor = None
        self.strategies: dict = {}            # 单品种策略
        self.pair_strategies: dict = {}       # 配对策略
        self._strat_fp: dict[str, str] = {}
        self._lock_file = None
        self.paused = False
        self.pause_reason: str | None = None
        self.degraded = False
        self.degraded_reason: str | None = None
        self._degraded_since = 0.0
        self._next_retry = 0.0
        self._retry_n = 0
        self.equity: float | None = None
        self.exch_positions: dict = {}
        self.last_error: str | None = None
        self._last_trail: dict[str, float] = {}
        self._dirty = False
        self.started = False
        if strategy_cfgs is not None:
            self.set_strategies(strategy_cfgs)

    # ---------- 生命周期 ----------
    def fingerprint(self) -> str:
        return runner_fingerprint(self.acct)

    def _build_executor(self):
        costs = self.engine.costs
        if self.acct.dry_run:
            from .executor_paper import PaperExecutor
            r = self.acct.risk
            capital = float(r.capital_usd or r.paper_capital_usd)
            return PaperExecutor(self.name, self.engine.market, costs, capital, str(self.engine.state_dir))
        from .executor_live import LiveExecutor
        return LiveExecutor(self.acct, self.engine.market, costs, self.engine.perp_dexs())

    def startup(self) -> list[str]:
        """获取账户锁 → 创建执行器 → 对账（保证宕机重启后所有仓位都有止损）。"""
        self._lock_file = acquire_lock(Path(self.engine.state_dir) / f"{self.name}.lock")
        mode = "模拟盘" if self.acct.dry_run else "实盘"
        self.log.info("账户启动（%s，网络 %s，策略 %s）", mode, self.acct.network, list(self.acct.strategies))
        try:
            self.executor = self._build_executor()
        except Exception as e:  # noqa: BLE001
            self._enter_degraded(f"执行器创建失败: {e}")
            self.started = True
            return []
        if not self.acct.dry_run:
            try:
                uf = self.engine.info.post({"type": "userFees", "user": self.acct.query_address}, retries=2)
                self.fees.update_from_user_fees(uf or {})
                self.log.info("已加载实际费率：taker %.4f%% maker %.4f%%（未含 HIP-3 部署方系数）",
                              self.fees.base_taker * 100, self.fees.base_maker * 100)
            except Exception as e:  # noqa: BLE001
                self.log.warning("查询 userFees 失败，使用配置费率: %s", e)
        events = self._reconcile("启动对账")
        self.started = True
        return events

    def shutdown(self) -> None:
        """优雅退出：不平仓（交易所侧有原生 TP/SL），保存状态、释放锁。"""
        with self.lock:
            try:
                self.state.save()
                if self.executor is not None and hasattr(self.executor, "save"):
                    self.executor.save()
            except Exception as e:  # noqa: BLE001
                self.log.error("保存状态失败: %s", e)
            if self._lock_file is not None:
                try:
                    release_lock(self._lock_file)
                except Exception:  # noqa: BLE001
                    pass
                self._lock_file = None
        self.log.info("账户已停止（仓位保留，由交易所止盈止损单保护）")

    def set_strategies(self, strategy_cfgs: dict) -> None:
        """按配置构建/更新本账户使用的策略实例（只重建配置有变化的策略）。"""
        from .strategies import PairStrategy, build_strategy
        want = {}
        for sname in self.acct.strategies:
            cfg = (strategy_cfgs or {}).get(sname)
            if cfg is None:
                self.log.warning("策略 %s 未在 strategies.yaml 中定义，已忽略", sname)
                continue
            if not cfg.get("enabled", True):
                continue
            want[sname] = cfg
        with self.lock:
            for sname in list(self._strat_fp):
                if sname not in want:
                    self.strategies.pop(sname, None)
                    self.pair_strategies.pop(sname, None)
                    self._strat_fp.pop(sname, None)
                    self.log.info("策略 %s 已从本账户移除（已有仓位继续由止盈止损保护）", sname)
            for sname, cfg in want.items():
                fp = yaml.safe_dump(cfg, sort_keys=True)
                if self._strat_fp.get(sname) == fp:
                    continue
                try:
                    st = build_strategy(sname, cfg)
                except Exception as e:  # noqa: BLE001
                    self.log.error("策略 %s 构建失败: %s", sname, e)
                    continue
                self.strategies.pop(sname, None)
                self.pair_strategies.pop(sname, None)
                (self.pair_strategies if isinstance(st, PairStrategy) else self.strategies)[sname] = st
                verb = "更新" if sname in self._strat_fp else "加载"
                self._strat_fp[sname] = fp
                self.log.info("策略 %s 已%s（%s %s）", sname, verb, cfg.get("type"), cfg.get("interval", ""))

    # ---------- 降级 / 对账 ----------
    def _enter_degraded(self, reason: str) -> None:
        if not self.degraded:
            self.log.error("进入降级模式（禁止开新仓，稍后自动重试）：%s", reason)
            self._degraded_since = time.time()
        self.degraded = True
        self.degraded_reason = reason
        self._retry_n += 1
        self._next_retry = time.time() + min(120.0, 5 * 2 ** min(self._retry_n, 5)) * (0.7 + random.random() * 0.6)

    def _reconcile(self, title: str) -> list[str]:
        ex = self.executor
        before = dict(self.state.positions)
        try:
            positions = ex.positions()
            orders = ex.open_orders()
            events = reconcile(self.state, positions, orders, ex, price_fn=self._price)
            self._ledger_after_reconcile(before, events, title)
        except ExecutorUnavailable as e:
            self._enter_degraded(f"{title}失败（交易所不可用）: {e}")
            return []
        except Exception as e:  # noqa: BLE001
            self._enter_degraded(f"{title}异常: {e}")
            return []
        self.exch_positions = positions
        if self.degraded:
            self.log.info("交易所恢复可用，已退出降级模式（降级持续 %.0f 秒）", time.time() - self._degraded_since)
        self.degraded = False
        self.degraded_reason = None
        self._retry_n = 0
        n = len(self.state.positions)
        self.log.info("%s完成：托管仓位 %d 个%s", title, n, f"，事件 {len(events)} 条" if events else "，无差异")
        return events

    def _price(self, coin: str) -> float:
        return self.engine.market.price(coin)

    def _equity_safe(self) -> float | None:
        try:
            return self.executor.equity() if self.executor else None
        except Exception:  # noqa: BLE001
            return None

    def _ledger_after_reconcile(self, before: dict, events: list[str], title: str) -> None:
        """对账后同步账本：交易所已平的仓位记平仓；接管的孤儿仓位记开仓；修正事件记流水。"""
        try:
            now_pos = self.state.positions
            for coin, mp in before.items():
                if coin not in now_pos and coin in self.ledger.open:
                    px = self._safe_price(coin) or mp.sl
                    self.ledger.record_close(coin, px, None, "对账：交易所已无仓位（出场价为估算）",
                                             fee=self._fee_est(coin, mp.size, px), equity_after=self._equity_safe())
            for coin, mp in now_pos.items():
                if coin not in self.ledger.open:
                    self.ledger.record_open(coin, mp.side, mp.size, mp.entry_px, mp.sl, mp.tp, mp.strategy,
                                            leverage=mp.leverage, equity_before=self._equity_safe() or 0.0,
                                            signal_reason="对账接管（重启前或外部开的仓位）", meta=mp.meta,
                                            pair_id=mp.pair_id)
            if events:
                self.ledger.event("对账修正", title=title, events=events)
        except Exception as e:  # noqa: BLE001
            self.log.error("对账后同步账本失败: %s", e)

    def _fee_est(self, coin: str, size: float, px: float) -> float:
        asset = self.engine.market.assets.get(coin)
        try:
            return size * px * self.fees.taker_rate(asset)
        except Exception:  # noqa: BLE001
            return size * px * float(self.engine.costs.get("taker_fee_bps", 4.5)) / 1e4

    # ---------- 开仓许可 ----------
    def entry_block_reason(self, coin: str, ts: int | None = None, manual: bool = False,
                           force: bool = False) -> str | None:
        ts = ts or now_ms()
        e = self.engine
        if e.killed:
            return "KILL 开关已触发，禁止开新仓"
        if self.executor is None:
            return "执行器未就绪"
        if self.degraded:
            return f"账户处于降级模式（{self.degraded_reason}）"
        if self.paused:
            return f"账户已暂停（{self.pause_reason}）"
        r = self.risk.can_open(self.state, ts)
        if r:
            return r
        if not manual and not e.feed_ok():
            return "实时行情不健康（已降级为 REST 轮询），只允许平仓/保护"
        if not force:
            sess = sessions.session_at(ts)
            allow = sessions.expand(e.allow_entries_in())
            if allow and sess not in allow:
                return f"当前美股时段为 {sess}，不在允许开仓时段 {sorted(allow)} 内"
            if not manual and not e.um_can_open(coin):
                return f"{coin} 不在当前品种池（仅平仓状态或已移出），不开新仓"
        return None

    # ---------- K 线驱动 ----------
    def on_bar_close(self, strategy, coin: str, candles: list, ts: int) -> None:
        with self.lock:
            mp = self.state.get_position(coin)
            pos = mp if (mp is not None and mp.strategy == strategy.name) else None
            try:
                sig = strategy.on_bar(coin, candles, pos, ts)
            except Exception as e:  # noqa: BLE001
                self.log.exception("策略 %s 在 %s 上计算异常: %s", strategy.name, coin, e)
                return
            if sig is None:
                return
            if isinstance(sig, ExitSignal):
                if pos is not None:
                    self.close_managed(coin, f"策略离场[{sig.strategy}]: {sig.reason}")
                return
            if isinstance(sig, StopUpdate):
                if pos is not None:
                    self.apply_stop_update(pos, float(sig.new_sl), f"策略[{sig.strategy}] {sig.reason}")
                return
            if isinstance(sig, Signal):
                if mp is not None:
                    return
                if not strategy.allowed(sig.side):
                    return
                self.trade_signal(sig, leverage=strategy.leverage)

    def trade_signal(self, sig: Signal, leverage: int | None = None, manual: bool = False,
                     force: bool = False) -> dict:
        """风控 → 下单 → 写状态 → 返回结果（中文）。"""
        with self.lock:
            ts = now_ms()
            coin = sig.coin
            tag = f"[{sig.strategy}] {coin} {_side_cn(sig.side == 'long')}"
            if self.state.get_position(coin) is not None:
                return {"ok": False, "消息": f"{coin} 已有托管仓位，不重复开仓"}
            reason = self.entry_block_reason(coin, ts, manual=manual, force=force)
            if reason:
                self.log.info("%s 信号被拒绝：%s", tag, reason)
                return {"ok": False, "消息": reason}
            try:
                asset = self.engine.market.asset(coin)
                equity = self.executor.equity()
                self.equity = equity
                reason = self.risk.update_daily(self.state, equity, self.acct.risk, ts)
                if reason:
                    return {"ok": False, "消息": reason}
                reason = self.risk.market_guard(asset, self.engine.recent_prices(coin), ts)
                if reason:
                    self.log.warning("%s 风控熔断：%s", tag, reason)
                    self.ledger.event("风控熔断", coin=coin, strategy=sig.strategy, reason=reason)
                    return {"ok": False, "消息": reason}
                sess = sessions.session_at(ts)
                pcfg = getattr(self.acct, "profile_cfg", None) or {}
                fa_cfg = FeeAwareConfig.from_dict(pcfg.get("fee_aware"))
                # 手动单尊重用户给定的止盈止损，不做费用调整
                adj, fmsg = (sig, "手动单不做费用调整") if manual else apply_fee_aware(sig, self.fees, asset, fa_cfg, sess)
                if adj is None:
                    self.log.info("%s 费用过滤拒绝：%s", tag, fmsg)
                    self.ledger.event("费用过滤拒绝", coin=coin, strategy=sig.strategy, reason=fmsg)
                    return {"ok": False, "消息": f"费用过滤：{fmsg}"}
                if adj.tp != sig.tp:
                    self.log.info("%s 费用调整：%s", tag, fmsg)
                sig = adj
                positions = self.executor.positions()
                eff = self._effective_risk(sig, sess)
                lev_req = leverage or 1
                dyn_cfg = pcfg.get("dynamic") or {}
                if dyn_cfg.get("enabled", True) and not (manual and leverage):
                    import dataclasses
                    from .sizing import DynamicSizer, drawdown_stats
                    try:
                        dd, streak = drawdown_stats(self.ledger.trades(days=30), equity)
                    except Exception:  # noqa: BLE001
                        dd, streak = 0.0, 0
                    dec = DynamicSizer(dyn_cfg).decide(
                        sig, equity, float(eff.risk_per_trade_pct), int(self.acct.risk.max_positions),
                        int(self.acct.risk.max_leverage), int(asset.max_leverage or 1), positions, dd, streak)
                    if not manual:   # 手动单的仓位由用户决定，只采用动态杠杆
                        eff = dataclasses.replace(eff, risk_per_trade_pct=float(eff.risk_per_trade_pct) * dec.risk_x)
                    # 策略配置的 leverage 视为上限（未配置则只受档位/品种上限约束）
                    lev_req = min(dec.leverage, int(leverage)) if (leverage and not manual) else dec.leverage
                    sig.meta = {**(sig.meta or {}), "risk_x": round(dec.risk_x, 3), "dyn_leverage": lev_req,
                                "dd_pct": round(dd, 2), "loss_streak": streak}
                    self.log.info("%s 动态仓位：%s（回撤 %.1f%%，连亏 %d）", tag, dec.describe(), dd, streak)
                size, lev = self.risk.size_signal(sig, equity, asset, eff, lev_req, positions, now_ms=ts)
            except RiskRejected as e:
                self.log.info("%s 风控拒绝：%s", tag, e)
                self.ledger.event("风控拒绝", coin=coin, strategy=sig.strategy, reason=str(e))
                return {"ok": False, "消息": str(e)}
            except ExecutorUnavailable as e:
                self._enter_degraded(f"开仓前查询失败: {e}")
                return {"ok": False, "消息": f"交易所不可用：{e}"}
            except KeyError as e:
                return {"ok": False, "消息": str(e)}
            self.log.info("%s 开仓：数量 %s 杠杆 %dx 入场≈%s 止损 %s 止盈 %s（%s）",
                          tag, size, lev, sig.entry, sig.sl, sig.tp, sig.reason)
            try:
                r = self.executor.open_position(coin, sig.side == "long", size, sig.sl, sig.tp, lev)
            except ExecutorUnavailable as e:
                self._enter_degraded(f"下单时交易所不可用: {e}")
                self.risk.record_order_result(self.state, False, ts)
                return {"ok": False, "消息": f"交易所不可用：{e}（重连后会自动对账）"}
            except Exception as e:  # noqa: BLE001
                self.log.exception("%s 下单异常: %s", tag, e)
                self.risk.record_order_result(self.state, False, ts)
                return {"ok": False, "消息": f"下单异常：{e}"}
            pause = self.risk.record_order_result(self.state, bool(r.ok), ts)
            if pause:
                self.log.warning(pause)
                self.ledger.event("风控暂停", reason=pause)
            if not r.ok or r.filled_sz <= 0:
                self.last_error = r.error
                self.log.warning("%s 开仓失败：%s", tag, r.error)
                self.ledger.event("拒单", coin=coin, strategy=sig.strategy, side=sig.side, size=size, error=r.error)
                return {"ok": False, "消息": f"开仓失败：{r.error}"}
            entry = r.avg_px or sig.entry
            mp = ManagedPosition(
                coin=coin, side=sig.side, size=r.filled_sz, entry_px=entry, sl=sig.sl, tp=sig.tp,
                strategy=sig.strategy, opened_ms=ts, trail_dist=sig.trail_dist, max_hold_ms=sig.max_hold_ms,
                best_px=entry, initial_risk=abs(entry - sig.sl), sl_oid=r.sl_oid, tp_oid=r.tp_oid,
                leverage=lev, meta={"reason": sig.reason, **(sig.meta or {})},
            )
            self.state.add_position(mp)
            fee = (r.raw or {}).get("fee") if isinstance(r.raw, dict) else None
            try:
                self.ledger.record_open(coin, sig.side, r.filled_sz, entry, sig.sl, sig.tp, sig.strategy,
                                        ref_px=sig.entry, fee=float(fee) if fee is not None else
                                        self._fee_est(coin, r.filled_sz, entry), leverage=lev,
                                        equity_before=equity, signal_reason=sig.reason, meta=sig.meta, ts=ts)
            except Exception as e:  # noqa: BLE001
                self.log.error("账本记录开仓失败: %s", e)
            self.log.info("%s 已开仓：成交 %s @ %s，止损单 %s，止盈单 %s", tag, r.filled_sz, entry, r.sl_oid, r.tp_oid)
            return {"ok": True, "消息": f"已开仓 {coin} {_side_cn(sig.side == 'long')} {r.filled_sz} @ {entry}",
                    "仓位": mp.to_dict()}

    def _effective_risk(self, sig: Signal, session: str):
        """按“含往返成本的单位风险”与档位时段系数折算有效风险比例（RiskManager 只按 |entry-sl| 计算）。"""
        import dataclasses
        r = self.acct.risk
        factor = 1.0
        gross = abs(sig.entry - sig.sl)
        net = float((sig.meta or {}).get("risk_per_unit_net") or 0)
        if net > gross > 0:
            factor *= gross / net
        pmap = ((getattr(self.acct, "profile_cfg", None) or {}).get("session_size_x") or {})
        if session in pmap:
            rm = self.risk.size_multiplier(session)
            pm = float(pmap[session])
            if rm > 0 and pm < rm:
                factor *= pm / rm     # 取 风控时段系数 与 档位时段系数 的较小值
        if factor >= 0.9999:
            return r
        return dataclasses.replace(r, risk_per_trade_pct=float(r.risk_per_trade_pct) * factor)

    # ---------- 平仓 ----------
    def close_managed(self, coin: str, reason: str, size: float | None = None) -> dict:
        with self.lock:
            mp = self.state.get_position(coin)
            if self.executor is None:
                return {"ok": False, "消息": "执行器未就绪"}
            try:
                r = self.executor.close_position(coin, size, reason=reason)
            except ExecutorUnavailable as e:
                self._enter_degraded(f"平仓时交易所不可用: {e}")
                return {"ok": False, "消息": f"交易所不可用：{e}（交易所侧止损单仍有效）"}
            except Exception as e:  # noqa: BLE001
                self.log.exception("%s 平仓异常: %s", coin, e)
                return {"ok": False, "消息": f"平仓异常：{e}"}
            if not r.ok:
                self.log.warning("%s 平仓失败：%s", coin, r.error)
                return {"ok": False, "消息": f"平仓失败：{r.error}"}
            if mp is None:
                self.log.info("%s 已平仓（无托管记录）：%s @ %s，原因：%s", coin, r.filled_sz, r.avg_px, reason)
                return {"ok": True, "消息": f"{coin} 已平仓"}
            partial = size is not None and r.filled_sz < mp.size - 1e-12
            exit_px = r.avg_px or self._safe_price(coin) or mp.entry_px
            fee = (r.raw or {}).get("fee") if isinstance(r.raw, dict) else None
            self._record(mp, r.filled_sz or (size or mp.size), exit_px, reason,
                         float(fee) if fee is not None else None, ref_px=self._safe_price(coin))
            if partial:
                mp.size = round(mp.size - r.filled_sz, 10)
                try:
                    pr = self.executor.ensure_protection(coin, mp.is_long, mp.size, mp.sl, mp.tp)
                    if pr.ok and pr.sl_oid:
                        mp.sl_oid = pr.sl_oid
                except Exception as e:  # noqa: BLE001
                    self.log.error("%s 部分平仓后重挂保护单失败: %s（下一轮对账重试）", coin, e)
                self.state.save()
            else:
                self.state.remove_position(coin)
                self._last_trail.pop(coin, None)
            self.log.info("%s 平仓：%s @ %s，原因：%s", coin, r.filled_sz, exit_px, reason)
            return {"ok": True, "消息": f"{coin} 已平仓 {r.filled_sz} @ {exit_px}"}

    def _safe_price(self, coin: str) -> float | None:
        try:
            return self._price(coin)
        except Exception:  # noqa: BLE001
            return None

    def _record(self, mp: ManagedPosition, size: float, exit_px: float, reason: str,
                fees: float | None = None, ref_px: float | None = None) -> float:
        """平仓记账：state 交易记录（TradeRecord）+ Ledger 明细。fees 为本次出场手续费。"""
        sign = 1 if mp.is_long else -1
        pnl = (exit_px - mp.entry_px) * size * sign
        exit_fee = fees if fees is not None else self._fee_est(mp.coin, size, exit_px)
        try:
            self.ledger.record_close(mp.coin, exit_px, size if size < mp.size - 1e-12 else None, reason,
                                     fee=exit_fee, ref_px=ref_px, equity_after=self._equity_safe())
        except Exception as e:  # noqa: BLE001
            self.log.error("账本记录平仓失败: %s", e)
        fees = exit_fee + self._fee_est(mp.coin, size, mp.entry_px)
        try:
            self.state.record_trade(TradeRecord(
                account=self.name, strategy=mp.strategy, coin=mp.coin, side=mp.side, size=size,
                entry_px=mp.entry_px, exit_px=exit_px, opened_ms=mp.opened_ms, closed_ms=now_ms(),
                pnl=round(pnl - fees, 6), fees=round(fees, 6), reason=reason, pair_id=mp.pair_id))
        except Exception as e:  # noqa: BLE001
            self.log.error("写交易记录失败: %s", e)
        return pnl

    # ---------- 实时价驱动 ----------
    def on_tick(self, coin: str, px: float, ts: int) -> None:
        """实时价：模拟盘撮合 TP/SL；软件移动止损。"""
        if self.executor is None:
            return
        with self.lock:
            if self.acct.dry_run:
                try:
                    events = self.executor.on_price(coin, px, ts) or []
                except Exception as e:  # noqa: BLE001
                    self.log.error("模拟盘撮合异常(%s): %s", coin, e)
                    events = []
                for ev in events:
                    self._on_paper_event(ev, px)
            mp = self.state.get_position(coin)
            if mp is not None:
                self.ledger.on_price(coin, px)
                self._trail(mp, px)
                mp = self.state.get_position(coin)
                if mp is not None:
                    self._partial_take_profit(mp, px)

    def _on_paper_event(self, ev: dict, px: float) -> None:
        coin = ev.get("coin")
        mp = self.state.get_position(coin) if coin else None
        kind = str(ev.get("reason") or ev.get("type") or ev.get("kind") or "")
        exit_px = float(ev.get("px") or ev.get("exit_px") or ev.get("fill_px") or px)
        size = float(ev.get("size") or ev.get("sz") or (mp.size if mp else 0))
        if mp is None:
            self.log.info("模拟盘触发 %s %s @ %s（无托管记录）", coin, kind, exit_px)
            return
        cn = {"sl": "止损", "tp": "止盈", "liq": "强平"}.get(kind.lower(), kind)
        fees = ev.get("fee", ev.get("fees"))
        self._record(mp, size or mp.size, exit_px, f"模拟盘触发{cn}", float(fees) if fees is not None else None)
        if size and size < mp.size - 1e-12:
            mp.size = round(mp.size - size, 10)
            self.state.save()
        else:
            self.state.remove_position(coin)
        self.log.info("%s 模拟盘触发%s：%s @ %s", coin, cn, size, exit_px)
        self._on_leg_closed(mp)

    def _partial_take_profit(self, mp: ManagedPosition, px: float) -> None:
        """分批止盈：浮盈达到 partial_r × 初始风险（+往返成本）时平掉 partial_frac，剩余仓位止损移到真正保本价，
        继续由结构/移动止损跟随（让利润奔跑）。每个仓位只执行一次；配对腿与孤儿仓位不参与。"""
        cfg = ((getattr(self.acct, "profile_cfg", None) or {}).get("take_profit") or {})
        if not cfg.get("enabled", True) or mp.pair_id or px <= 0:
            return
        meta = mp.meta if isinstance(mp.meta, dict) else {}
        if meta.get("partial_done") or meta.get("orphan") or not mp.initial_risk or mp.initial_risk <= 0:
            return
        r_mult = float(cfg.get("partial_r", 2.0))
        frac = float(cfg.get("partial_frac", 0.33))
        cost = float(meta.get("cost_per_unit") or 0.0)
        sign = 1 if mp.is_long else -1
        target = mp.entry_px + sign * (r_mult * mp.initial_risk + cost)
        if (mp.is_long and px < target) or ((not mp.is_long) and px > target):
            return
        try:
            szd = self.engine.market.asset(mp.coin).sz_decimals
        except KeyError:
            return
        part = round_sz(mp.size * frac, szd)
        rest = mp.size - part
        min_ntl = float(cfg.get("min_notional_usd", 10.0))
        if part * px < min_ntl or rest * px < min_ntl:
            meta["partial_done"] = "skipped"
            mp.meta = meta
            self.state.save()
            self.log.info("%s 到达分批止盈 %.1fR，但分批后金额 < $%.0f，跳过分批（继续由移动止损管理）",
                          mp.coin, r_mult, min_ntl)
            return
        meta["partial_done"] = True          # 先标记，防止并发 tick 重复执行
        mp.meta = meta
        self.state.save()
        res = self.close_managed(mp.coin, f"分批止盈 {r_mult:g}R（{frac:.0%}）", size=part)
        if not res.get("ok"):
            meta["partial_done"] = False
            mp.meta = meta
            self.state.save()
            self.log.warning("%s 分批止盈失败：%s（下次 tick 重试）", mp.coin, res.get("消息"))
            return
        self.ledger.event("分批止盈", coin=mp.coin, r=r_mult, frac=frac, size=part, px=px)
        if cfg.get("breakeven_after", True):
            cur = self.state.get_position(mp.coin)
            if cur is not None:
                be = cur.entry_px + sign * cost
                self.apply_stop_update(cur, be, "分批止盈后止损移至保本（含手续费）")

    def _trail(self, mp: ManagedPosition, px: float) -> None:
        """浮盈达 1R 后启用移动止损：只朝有利方向移动，变化 >0.1% 且节流后才改单。"""
        if px <= 0:
            return
        best = mp.best_px or mp.entry_px
        nb = max(best, px) if mp.is_long else min(best, px)
        if nb != best:
            mp.best_px = nb
            self._dirty = True
        if not mp.trail_dist or not mp.initial_risk or mp.initial_risk <= 0:
            return
        gain = (nb - mp.entry_px) if mp.is_long else (mp.entry_px - nb)
        if gain < mp.initial_risk:
            return
        new_sl = nb - mp.trail_dist if mp.is_long else nb + mp.trail_dist
        if mp.is_long and (new_sl <= mp.sl or new_sl >= px):
            return
        if (not mp.is_long) and (new_sl >= mp.sl or new_sl <= px):
            return
        if abs(new_sl - mp.sl) / max(mp.sl, 1e-12) < TRAIL_MIN_CHANGE:
            return
        t = time.time()
        if t - self._last_trail.get(mp.coin, 0) < TRAIL_THROTTLE_S:
            return
        self._last_trail[mp.coin] = t
        try:
            r = self.executor.replace_stop(mp.coin, mp.is_long, mp.size, new_sl, mp.sl_oid)
        except ExecutorUnavailable as e:
            self._enter_degraded(f"移动止损改单失败: {e}")
            return
        except Exception as e:  # noqa: BLE001
            self.log.error("%s 移动止损改单异常: %s", mp.coin, e)
            return
        if r.ok:
            old = mp.sl
            mp.sl = new_sl
            mp.sl_oid = r.sl_oid or r.oid or mp.sl_oid
            self.state.save()
            self._dirty = False
            self.log.info("%s 移动止损 %s → %s（最优价 %s）", mp.coin, round(old, 6), round(new_sl, 6), nb)
            self.ledger.record_stop_move(mp.coin, new_sl, f"移动止损（最优价 {nb}）")
        else:
            self.log.warning("%s 移动止损改单失败：%s（旧止损仍有效）", mp.coin, r.error)

    def apply_stop_update(self, mp: ManagedPosition, new_sl: float, reason: str) -> bool:
        """策略驱动的止损移动：只接受朝有利方向（多头上移、空头下移），且不越过当前价。"""
        if new_sl <= 0:
            return False
        if (mp.is_long and new_sl <= mp.sl) or ((not mp.is_long) and new_sl >= mp.sl):
            return False
        px = self._safe_price(mp.coin)
        if px and ((mp.is_long and new_sl >= px) or ((not mp.is_long) and new_sl <= px)):
            self.log.info("%s 止损更新 %s 已越过当前价 %s，忽略（%s）", mp.coin, new_sl, px, reason)
            return False
        try:
            r = self.executor.replace_stop(mp.coin, mp.is_long, mp.size, new_sl, mp.sl_oid)
        except ExecutorUnavailable as e:
            self._enter_degraded(f"止损更新失败: {e}")
            return False
        except Exception as e:  # noqa: BLE001
            self.log.error("%s 止损更新异常: %s", mp.coin, e)
            return False
        if not r.ok:
            self.log.warning("%s 止损更新失败：%s（旧止损仍有效）", mp.coin, r.error)
            return False
        old = mp.sl
        mp.sl = new_sl
        mp.sl_oid = r.sl_oid or r.oid or mp.sl_oid
        self.state.save()
        self.ledger.record_stop_move(mp.coin, new_sl, reason)
        self.log.info("%s 止损 %s → %s（%s）", mp.coin, round(old, 6), round(new_sl, 6), reason)
        return True

    # ---------- 每轮管理 ----------
    def manage(self, ts: int | None = None) -> None:
        """时间止损、交易所侧平仓同步、孤儿仓位对账、日内亏损、降级恢复。"""
        ts = ts or now_ms()
        with self.lock:
            if self.executor is None:
                if time.time() >= self._next_retry:
                    try:
                        self.executor = self._build_executor()
                        self._reconcile("执行器重建后对账")
                    except Exception as e:  # noqa: BLE001
                        self._enter_degraded(f"执行器创建失败: {e}")
                return
            if self.degraded:
                if time.time() >= self._next_retry:
                    self._reconcile("恢复对账")
                return
            try:
                positions = self.executor.positions()
                self.equity = self.executor.equity()
            except ExecutorUnavailable as e:
                self._enter_degraded(f"查询仓位失败: {e}")
                return
            self.exch_positions = positions
            self._sync_with_exchange(positions)
            # 实时行情不健康时，用 REST 价格驱动保护逻辑（模拟盘撮合 + 移动止损）
            if not self.engine.feed_ok():
                for coin in list(self.state.positions):
                    px = self._safe_price(coin)
                    if px:
                        self.on_tick(coin, px, ts)
            # 时间止损
            for coin, mp in list(self.state.positions.items()):
                if mp.max_hold_ms and ts - mp.opened_ms >= mp.max_hold_ms:
                    self.close_managed(coin, f"时间止损（持仓超过 {mp.max_hold_ms / 3_600_000:.1f} 小时）")
            # 日内亏损
            try:
                reason = self.risk.update_daily(self.state, self.equity, self.acct.risk, ts)
                if reason and self.acct.risk.close_all_on_daily_limit and self.state.positions:
                    self.log.warning("触发日内亏损上限且配置为全部平仓：%s", reason)
                    self.close_all(reason)
            except Exception as e:  # noqa: BLE001
                self.log.error("日内亏损检查异常: %s", e)
            if self._dirty:
                self.state.save()
                self._dirty = False
            self.ledger.flush_excursions()

    def _sync_with_exchange(self, positions: dict) -> None:
        """交易所侧已平仓（触发 TP/SL/强平）→ 记录并移除；交易所有仓本地无 → 对账托管。"""
        need_reconcile = False
        for coin, mp in list(self.state.positions.items()):
            ep = positions.get(coin)
            if ep is None or abs(ep.szi) <= 0:
                px = self._safe_price(coin) or mp.sl
                # 估算出场价：更接近止盈还是止损
                exit_px = px
                if mp.tp and abs(px - mp.tp) < abs(px - mp.sl):
                    exit_px, why = mp.tp, "止盈"
                else:
                    exit_px, why = mp.sl, "止损"
                self._record(mp, mp.size, exit_px, f"交易所侧已平仓（推测触发{why}，出场价为估算）")
                self.state.remove_position(coin)
                self.log.info("%s 交易所侧已无仓位（推测触发%s @≈%s），已同步本地记录", coin, why, exit_px)
                self._on_leg_closed(mp)
            elif abs(abs(ep.szi) - mp.size) > 1e-9 or (ep.szi > 0) != mp.is_long:
                need_reconcile = True
        for coin, ep in positions.items():
            if abs(ep.szi) > 0 and coin not in self.state.positions:
                need_reconcile = True
        if need_reconcile:
            self._reconcile("仓位差异对账")

    # ---------- 配对 ----------
    def _on_leg_closed(self, mp: ManagedPosition) -> None:
        """配对的一条腿被平（止损等）→ 平掉另一条腿，避免裸露单边敞口。"""
        if not mp.pair_id:
            return
        pair = self.state.pairs.get(mp.pair_id)
        if not pair:
            return
        other = pair.get("short_coin") if mp.coin == pair.get("long_coin") else pair.get("long_coin")
        if other and self.state.get_position(other) is not None:
            self.log.warning("配对 %s 的一条腿 %s 已平，立即平另一条腿 %s", mp.pair_id, mp.coin, other)
            self.close_managed(other, f"配对另一腿已平（{mp.coin}）")
        self.state.remove_pair(mp.pair_id)

    def evaluate_pairs(self, ts: int) -> None:
        for st in list(self.pair_strategies.values()):
            open_pairs = {pid: p for pid, p in self.state.pairs.items() if p.get("strategy") == st.name}
            try:
                universe = self.engine.universe_list()
                syms = st.symbols(universe)
                sigs = st.evaluate(self.engine.market, syms, open_pairs, ts)
            except Exception as e:  # noqa: BLE001
                self.log.exception("配对策略 %s 评估异常: %s", st.name, e)
                continue
            for sig in sigs or []:
                try:
                    self.trade_pair(sig, st)
                except Exception as e:  # noqa: BLE001
                    self.log.exception("配对信号处理异常: %s", e)

    def trade_pair(self, sig: PairSignal, st=None) -> dict:
        with self.lock:
            if sig.action == "close":
                pair = self.state.pairs.get(sig.pair_id or "")
                if not pair:
                    return {"ok": False, "消息": "配对不存在"}
                res = []
                for c in (pair.get("long_coin"), pair.get("short_coin")):
                    if c and self.state.get_position(c) is not None:
                        res.append(self.close_managed(c, f"配对平仓：{sig.reason}"))
                if all(r.get("ok") for r in res):
                    self.state.remove_pair(sig.pair_id)
                self.log.info("配对 %s 平仓：%s", sig.pair_id, sig.reason)
                return {"ok": all(r.get("ok") for r in res), "结果": res}
            lc, sc = sig.long_coin, sig.short_coin
            if not lc or not sc:
                return {"ok": False, "消息": "配对信号缺少腿"}
            if self.state.get_position(lc) or self.state.get_position(sc):
                return {"ok": False, "消息": "配对腿已有仓位"}
            ts = now_ms()
            reason = self.entry_block_reason(lc, ts, force=True) or self.entry_block_reason(sc, ts, force=True)
            sess = sessions.session_at(ts)
            allow = sessions.expand(self.engine.allow_entries_in())
            if not reason and allow and sess not in allow:
                reason = f"当前美股时段为 {sess}，不允许开仓"
            if not reason and not self.engine.um_can_open_ticker(sig.ticker):
                reason = f"{sig.ticker} 不在当前品种池"
            if reason:
                self.log.info("配对 %s 开仓被拒绝：%s", sig.ticker, reason)
                return {"ok": False, "消息": reason}
            lev = int(getattr(st, "leverage", 2) if st else 2)
            legs = []
            for coin, side in ((lc, "long"), (sc, "short")):
                px = self._price(coin)
                f = PAIR_LEG_SL_PCT / 100
                sl = px * (1 - f) if side == "long" else px * (1 + f)
                asset = self.engine.market.asset(coin)
                size = round_sz(sig.notional_usd / px, asset.sz_decimals)
                legs.append((coin, side, size, sl))
            if any(l[2] * self._price(l[0]) < 10.5 for l in legs):
                return {"ok": False, "消息": "配对名义金额过小（单腿需 ≥ $10）"}
            opened = []
            for coin, side, size, sl in legs:
                try:
                    r = self.executor.open_position(coin, side == "long", size, sl, None, lev)
                except ExecutorUnavailable as e:
                    self._enter_degraded(f"配对下单时交易所不可用: {e}")
                    r = None
                self.risk.record_order_result(self.state, bool(r and r.ok), ts)
                if r is None or not r.ok or r.filled_sz <= 0:
                    self.log.warning("配对 %s 腿 %s 开仓失败：%s，回滚已开腿", sig.ticker, coin, r.error if r else "交易所不可用")
                    for oc, _ in opened:
                        self.close_managed(oc, "配对另一腿开仓失败，回滚")
                    return {"ok": False, "消息": f"配对开仓失败（{coin}）"}
                entry = r.avg_px or self._price(coin)
                mp = ManagedPosition(coin=coin, side=side, size=r.filled_sz, entry_px=entry, sl=sl, tp=None,
                                     strategy=sig.strategy, opened_ms=ts, best_px=entry,
                                     initial_risk=abs(entry - sl), sl_oid=r.sl_oid, pair_id=sig.pair_id,
                                     leverage=lev, meta={"spread_bps": sig.spread_bps})
                self.state.add_position(mp)
                opened.append((coin, mp))
            dexs = list(getattr(st, "dexs", []) or [])
            dl, ds = lc.split(":")[0], sc.split(":")[0]
            dir_ = 1 if (dl in dexs and ds in dexs and dexs.index(dl) < dexs.index(ds)) else -1
            self.state.add_pair(sig.pair_id, {"strategy": sig.strategy, "ticker": sig.ticker, "long_coin": lc,
                                              "short_coin": sc, "dir": dir_, "opened_ms": ts,
                                              "notional_usd": sig.notional_usd, "entry_spread_bps": sig.spread_bps})
            self.log.info("配对开仓 %s：多 %s / 空 %s，价差 %.1fbp（%s）", sig.ticker, lc, sc, sig.spread_bps, sig.reason)
            return {"ok": True, "消息": f"配对已开仓 {sig.pair_id}"}

    # ---------- 手动交易 ----------
    def manual_open(self, coin: str, side: str, size_usd: float | None = None, risk_pct: float | None = None,
                    sl_pct: float | None = None, tp_pct: float | None = None, sl: float | None = None,
                    tp: float | None = None, leverage: int | None = None, trail_pct: float | None = None,
                    force: bool = False, **_ignored) -> dict:
        """主观手动开仓：size_usd 或 risk_pct 二选一；止损必填（sl_pct 或 sl 价格）。"""
        side = str(side).lower()
        if side in ("buy", "b", "多", "做多"):
            side = "long"
        if side in ("sell", "s", "空", "做空"):
            side = "short"
        if side not in ("long", "short"):
            return {"ok": False, "消息": "side 必须是 long 或 short"}
        try:
            px = float(self._price(coin))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "消息": f"无法获取 {coin} 价格：{e}"}
        is_long = side == "long"
        if sl is None and sl_pct is None:
            return {"ok": False, "消息": "必须提供止损（sl_pct 或 sl 价格），没有止损不允许开仓"}
        if sl is None:
            sl = px * (1 - float(sl_pct) / 100) if is_long else px * (1 + float(sl_pct) / 100)
        if tp is None and tp_pct is not None:
            tp = px * (1 + float(tp_pct) / 100) if is_long else px * (1 - float(tp_pct) / 100)
        risk_cfg = self.acct.risk
        if size_usd is not None:
            # 把名义金额换算成等效风险比例，复用风控仓位计算（仍受各项上限约束）
            try:
                eq = self.executor.equity() if self.executor else 0
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "消息": f"查询权益失败：{e}"}
            if eq <= 0:
                return {"ok": False, "消息": "账户权益为 0"}
            risk_pct = float(size_usd) / px * abs(px - float(sl)) / eq * 100
        if risk_pct is None:
            return {"ok": False, "消息": "必须提供 size_usd 或 risk_pct"}
        import dataclasses
        orig = self.acct.risk
        self.acct.risk = dataclasses.replace(risk_cfg, risk_per_trade_pct=float(risk_pct))
        try:
            sig = Signal(coin=coin, side=side, entry=px, sl=float(sl), tp=float(tp) if tp else None,
                         strategy=MANUAL, reason="手动下单",
                         trail_dist=px * float(trail_pct) / 100 if trail_pct else None)
            lev = int(leverage) if leverage else None   # 未指定杠杆 → 动态杠杆
            return self.trade_signal(sig, leverage=lev, manual=True, force=force)
        finally:
            self.acct.risk = orig

    def manual_close(self, coin: str | None = None, all_: bool = False) -> dict:
        if all_:
            return {"ok": True, "结果": self.close_all("手动全部平仓")}
        if not coin:
            return {"ok": False, "消息": "需要 coin 或 all"}
        mp = self.state.get_position(coin)
        if mp is not None and mp.pair_id and mp.pair_id in self.state.pairs:
            return self.trade_pair(PairSignal(mp.strategy, "", "close", pair_id=mp.pair_id, reason="手动平仓"))
        return self.close_managed(coin, "手动平仓")

    def close_all(self, reason: str = "全部平仓") -> list[dict]:
        out = []
        with self.lock:
            coins = set(self.state.positions)
            try:
                if self.executor is not None:
                    coins |= {c for c, p in self.executor.positions().items() if abs(p.szi) > 0}
            except Exception as e:  # noqa: BLE001
                self.log.error("全部平仓前查询仓位失败: %s", e)
            for coin in sorted(coins):
                out.append({"coin": coin, **self.close_managed(coin, reason)})
            if all(r.get("ok") for r in out):
                self.state.pairs.clear()
                self.state.save()
        self.log.warning("全部平仓（%s）：%d 个品种", reason, len(out))
        return out

    def weekend_reduce(self, policy: str) -> bool:
        """周末策略：reduce 平一半，flat 全平。返回是否全部成功。"""
        ok = True
        with self.lock:
            for coin, mp in list(self.state.positions.items()):
                if policy == "flat":
                    r = self.close_managed(coin, "周末策略：周五收盘前全部平仓")
                else:
                    asset = self.engine.market.assets.get(coin)
                    half = round_sz(mp.size / 2, asset.sz_decimals if asset else 4)
                    px = self._safe_price(coin) or mp.entry_px
                    if half <= 0 or (mp.size - half) * px < 10:
                        r = self.close_managed(coin, "周末策略：减半（剩余过小，全部平仓）")
                    else:
                        r = self.close_managed(coin, "周末策略：周五收盘前减半", size=half)
                ok = ok and bool(r.get("ok"))
        return ok

    # ---------- 暂停 / 状态 ----------
    def pause(self, reason: str = "手动暂停") -> None:
        self.paused, self.pause_reason = True, reason
        self.log.warning("暂停开新仓：%s", reason)

    def resume(self) -> None:
        self.paused, self.pause_reason = False, None
        self.state.resume()
        self.log.info("恢复开新仓")

    def status(self) -> dict:
        return {
            "账户": self.name,
            "模式": "模拟盘" if self.acct.dry_run else "实盘",
            "网络": self.acct.network,
            "权益": round(self.equity, 2) if self.equity is not None else None,
            "暂停": self.pause_reason if self.paused else False,
            "降级": self.degraded_reason if self.degraded else False,
            "停止开仓": self.state.halt_reason if self.state.halted else False,
            "策略": sorted(list(self.strategies) + list(self.pair_strategies)),
            "托管仓位": {c: {"方向": m.side, "数量": m.size, "入场": m.entry_px, "止损": m.sl, "止盈": m.tp,
                         "策略": m.strategy, "最优价": m.best_px} for c, m in self.state.positions.items()},
            "配对": list(self.state.pairs),
            "最近错误": self.last_error,
        }


def runner_fingerprint(acct: AccountConfig) -> str:
    return acct.fingerprint() + repr(acct.risk) + str(acct.api_url) + str(acct.dry_run)


# ===========================================================================
# Engine
# ===========================================================================
class Engine:
    def __init__(self, cfg: ConfigStore, *, start_feed: bool = True, start_api: bool = True,
                 info: InfoClient | None = None, state_dir: str | Path | None = None):
        self.cfg = cfg
        s = cfg.settings
        eng = s.get("engine", {}) or {}
        sd = Path(state_dir or eng.get("state_dir", "state"))
        self.state_dir = sd if sd.is_absolute() else ROOT / sd
        self.state_dir.mkdir(parents=True, exist_ok=True)
        net = (s.get("universe", {}) or {}).get("network", "mainnet")
        self.api_url = cfg.api_url(net)
        self.info = info or InfoClient(self.api_url)
        self.market = MarketData(self.info)
        self.candles = CandleStore(self.info, self.state_dir / "candles.db")
        sessions.configure(s.get("market_hours"))
        timeutil.configure(s.get("display_timezone"))
        self.um = UniverseManager(self.market, s.get("universe", {}) or {}, self.state_dir, candles=self.candles)
        self.feed = PriceFeed(ws_url_from_api(self.api_url), self.perp_dexs(), self.market,
                              **self._feed_kwargs()) if start_feed else None
        self.start_api = start_api
        self.api = None
        self.runners: dict[str, AccountRunner] = {}
        self._failed: dict[str, tuple[str, float]] = {}   # 启动失败的账户：(指纹, 下次重试时间)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.killed = False
        self.kill_reason: str | None = None
        self._apply_requested = True
        self._cfg_error: str | None = None
        self._market_next = 0.0
        self._market_fail = 0
        self.rest_ok = False
        self._next_sync: dict[tuple[str, str], int] = {}
        self._last_bar: dict[tuple[str, str], int] = {}
        self._price_hist: dict[str, deque] = {}
        self._tick_latest: dict[str, tuple[float, int]] = {}
        self._tick_event = threading.Event()
        self._tick_lock = threading.Lock()
        self._tick_thread: threading.Thread | None = None
        self.clock_drift_s: float | None = None
        self._clock_next = 0.0
        self.round = 0
        self.loop_ms = 0.0
        self.started_ts = time.time()
        self.errors: deque = deque(maxlen=20)
        self._engine_lock = None
        self._eng_state_path = self.state_dir / "engine_state.json"
        self.eng_state = self._load_eng_state()
        if self.feed:
            self.feed.add_listener(self._on_feed_tick)

    # ---------- 配置便捷 ----------
    @property
    def settings(self) -> dict:
        return self.cfg.settings

    @property
    def costs(self) -> dict:
        return self.cfg.costs

    def _engine_cfg(self) -> dict:
        return self.settings.get("engine", {}) or {}

    def _feed_kwargs(self) -> dict:
        f = self.settings.get("feed", {}) or {}
        return {"ping_interval": float(f.get("ping_seconds", 30)), "stale_after": float(f.get("stale_seconds", 75)),
                "max_backoff": float(f.get("max_backoff_seconds", 60))}

    def perp_dexs(self) -> list[str]:
        """需要关注的 HIP-3 dex：universe.dexs ∪ 配对策略 dexs ∪ 固定品种前缀。"""
        out = list((self.settings.get("universe", {}) or {}).get("dexs", ["xyz"]))
        for sc in (self.cfg.strategies or {}).values():
            for d in ((sc or {}).get("params", {}) or {}).get("dexs", []) or []:
                out.append(d)
            sym = (sc or {}).get("symbols")
            if isinstance(sym, list):
                out += [x.split(":")[0] for x in sym if ":" in x]
        return list(dict.fromkeys(out))

    def allow_entries_in(self) -> list[str]:
        return list((self.settings.get("market_hours", {}) or {}).get("allow_entries_in") or [])

    def universe_list(self) -> list[str]:
        return list(dict.fromkeys(list(self.um.active) + sorted(self.um.exit_only)))

    def um_can_open(self, coin: str) -> bool:
        return self.um.can_open(coin)

    def um_can_open_ticker(self, ticker: str) -> bool:
        t = str(ticker).split(":")[-1]
        return any(c.split(":")[-1] == t for c in self.um.active)

    def feed_ok(self) -> bool:
        return bool(self.feed and self.feed.is_healthy())

    def recent_prices(self, coin: str) -> list[tuple[int, float]]:
        h = self._price_hist.get(coin)
        if h:
            return list(h)
        # 无实时价时退化为 REST 最新价（时间戳 = 上次刷新时间）
        a = self.market.assets.get(coin)
        if a and a.px:
            return [(int(self.market.last_refresh * 1000), a.px)]
        return []

    # ---------- 实时价 ----------
    def _on_feed_tick(self, coin: str, px: float, ts: int) -> None:
        """WebSocket 线程：只记录价格并合并到队列，绝不阻塞。"""
        h = self._price_hist.get(coin)
        if h is None:
            h = self._price_hist[coin] = deque(maxlen=200)
        h.append((ts, px))
        while h and ts - h[0][0] > 120_000:
            h.popleft()
        with self._tick_lock:
            self._tick_latest[coin] = (px, ts)
        self._tick_event.set()

    def _tick_worker(self) -> None:
        while not self.stop_event.is_set():
            if not self._tick_event.wait(1.0):
                continue
            self._tick_event.clear()
            with self._tick_lock:
                batch, self._tick_latest = self._tick_latest, {}
            for runner in list(self.runners.values()):
                watched = set(runner.state.positions)
                if runner.acct.dry_run and hasattr(runner.executor, "watched_coins"):
                    try:
                        watched |= set(runner.executor.watched_coins())
                    except Exception:  # noqa: BLE001
                        pass
                for coin in watched & set(batch):
                    px, ts = batch[coin]
                    try:
                        runner.on_tick(coin, px, ts)
                    except Exception as e:  # noqa: BLE001
                        runner.log.exception("on_tick 异常(%s): %s", coin, e)

    def _rest_price_poll(self) -> None:
        """WebSocket 不健康时：REST 轮询 allMids 作为降级价格源。"""
        coins = set()
        for r in self.runners.values():
            coins |= set(r.state.positions)
        dexs = {c.split(":")[0] for c in coins if ":" in c}
        for d in dexs:
            try:
                mids = self.info.post({"type": "allMids", "dex": d}, retries=2)
            except Exception as e:  # noqa: BLE001
                log.warning("REST 轮询 %s 价格失败: %s", d, e)
                continue
            self.market.on_mids(mids or {})
            ts = now_ms()
            for c, v in (mids or {}).items():
                if c in coins:
                    try:
                        self._on_feed_tick(c, float(v), ts)
                    except (TypeError, ValueError):
                        pass

    # ---------- KILL ----------
    def _kill_paths(self) -> tuple[Path, Path]:
        return self.state_dir / "KILL", self.state_dir / "KILL_CLOSE"

    def kill(self, close: bool = False, reason: str = "手动") -> None:
        k, kc = self._kill_paths()
        k.write_text(f"{datetime.now().isoformat()} {reason}\n")
        if close:
            kc.write_text(f"{datetime.now().isoformat()} {reason}\n")
        self.check_kill()

    def unkill(self) -> None:
        for p in self._kill_paths():
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        if self.killed:
            log.warning("KILL 已解除，恢复正常开仓")
        self.killed, self.kill_reason = False, None

    def check_kill(self) -> None:
        k, kc = self._kill_paths()
        was = self.killed
        self.killed = k.exists() or kc.exists()
        if self.killed and not was:
            self.kill_reason = "KILL_CLOSE" if kc.exists() else "KILL"
            log.critical("检测到 KILL 开关（%s）：所有账户停止开新仓%s", self.kill_reason,
                         "，并全部平仓" if kc.exists() else "")
            for r in list(self.runners.values()):
                r.ledger.event("KILL", mode=self.kill_reason)
        elif was and not self.killed:
            log.warning("KILL 文件已删除，恢复开仓")
            self.kill_reason = None
            for r in list(self.runners.values()):
                r.ledger.event("解除KILL")
        if kc.exists():
            all_ok = True
            for r in list(self.runners.values()):
                if r.state.positions or r.exch_positions:
                    res = r.close_all("KILL_CLOSE 全部平仓")
                    all_ok = all_ok and all(x.get("ok") for x in res)
            if all_ok:
                kc.unlink(missing_ok=True)
                if not k.exists():
                    k.write_text(f"{datetime.now().isoformat()} 由 KILL_CLOSE 转为 KILL（已全部平仓）\n")
                log.warning("KILL_CLOSE 已完成全部平仓，保持 KILL 状态（禁止开新仓）")

    # ---------- 热加载 ----------
    def request_apply(self) -> None:
        self._apply_requested = True

    def reload_config(self) -> None:
        try:
            changed = self.cfg.reload_if_changed()
            if self._cfg_error:
                log.info("配置已修复并重新加载")
            self._cfg_error = None
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if msg != self._cfg_error:
                log.error("配置文件解析/校验失败，继续使用旧配置：%s", msg)
                self.errors.append(f"配置错误: {msg}")
            self._cfg_error = msg
            return
        if changed:
            log.info("检测到配置文件变化，热加载中（版本 %d）", self.cfg.version)
            self._apply_requested = True

    def apply_config(self) -> None:
        """按配置增删/重建账户 runner；单个账户失败不影响其他账户。"""
        self._apply_requested = False
        s = self.settings
        sessions.configure(s.get("market_hours"))
        try:
            timeutil.configure(s.get("display_timezone"))
        except Exception as e:  # noqa: BLE001
            log.error("display_timezone 无效: %s", e)
        with self.lock:
            self.um.update_config(s.get("universe", {}) or {})
        if self.feed:
            self.feed.set_dexs(self.perp_dexs())
        desired = {a.name: a for a in self.cfg.accounts()}
        for name in list(self.runners):
            r = self.runners[name]
            a = desired.get(name)
            if a is None or runner_fingerprint(a) != r.fingerprint():
                log.info("账户 %s %s，停止其运行实例", name, "已删除/停用" if a is None else "配置变化，重建")
                try:
                    r.shutdown()
                except Exception as e:  # noqa: BLE001
                    log.error("停止账户 %s 异常: %s", name, e)
                self.runners.pop(name, None)
        for name, a in desired.items():
            if name in self.runners:
                try:
                    self.runners[name].risk.update_params(s.get("risk_guard"))
                    self.runners[name].set_strategies(self.cfg.strategies)
                except Exception as e:  # noqa: BLE001
                    log.error("账户 %s 更新策略失败: %s", name, e)
                continue
            fp = runner_fingerprint(a)
            f = self._failed.get(name)
            if f and f[0] == fp and time.time() < f[1]:
                continue
            self._start_runner(a, fp)
        for name in list(self._failed):
            if name not in desired:
                self._failed.pop(name)

    def _start_runner(self, a: AccountConfig, fp: str) -> None:
        try:
            r = AccountRunner(a, self, self.cfg.strategies)
            events = r.startup()
            for ev in events:
                r.log.info("[启动对账] %s", ev)
            self.runners[a.name] = r
            self._failed.pop(a.name, None)
        except LockHeld as e:
            log.error("账户 %s 启动失败：%s", a.name, e)
            self._failed[a.name] = (fp, time.time() + 60)
        except Exception as e:  # noqa: BLE001
            log.exception("账户 %s 启动失败: %s（60 秒后重试）", a.name, e)
            self._failed[a.name] = (fp, time.time() + 60)

    # ---------- 行情 ----------
    def refresh_market(self, force: bool = False) -> bool:
        """周期刷新 metaAndAssetCtxs（失败指数退避，不影响其他步骤）。"""
        if not force and time.time() < self._market_next:
            return self.rest_ok
        dexs = list((self.settings.get("universe", {}) or {}).get("dexs", ["xyz"]))
        dexs = list(dict.fromkeys(dexs + self.perp_dexs()))
        try:
            self.market.refresh(dexs)
            self._market_fail = 0
            self.rest_ok = True
            self._market_next = time.time() + float(self._engine_cfg().get("market_refresh_seconds", 60))
        except Exception as e:  # noqa: BLE001
            self._market_fail += 1
            self.rest_ok = False
            delay = min(300.0, 5 * 2 ** min(self._market_fail, 6)) * (0.7 + random.random() * 0.6)
            self._market_next = time.time() + delay
            log.error("行情刷新失败（第 %d 次）: %s，%.0f 秒后重试", self._market_fail, e, delay)
        return self.rest_ok

    def check_clock(self) -> None:
        """用交易所 HTTP 响应头 Date 估算本机时钟漂移（每 10 分钟一次）。"""
        if time.time() < self._clock_next:
            return
        self._clock_next = time.time() + 600
        try:
            t0 = time.time()
            r = requests.post(self.api_url.rstrip("/") + "/info", json={"type": "perpDexs"}, timeout=10)
            t1 = time.time()
            srv = parsedate_to_datetime(r.headers["Date"]).timestamp()
            self.clock_drift_s = round((t0 + t1) / 2 - srv - 0.5, 2)   # Date 精度 1 秒，取中值
            lvl = logging.WARNING if abs(self.clock_drift_s) > 3 else logging.DEBUG
            log.log(lvl, "本机时钟与交易所相差约 %.1f 秒%s", self.clock_drift_s,
                    "（超过 3 秒，请开启 NTP 时间同步！K 线收盘判断与 nonce 可能受影响）" if lvl == logging.WARNING else "")
        except Exception as e:  # noqa: BLE001
            log.debug("时钟漂移检查失败: %s", e)

    # ---------- K 线同步 + 分发 ----------
    def _needed_series(self) -> dict[tuple[str, str], int]:
        """(coin, interval) → 需要的 K 线根数。"""
        need: dict[tuple[str, str], int] = {}
        uni = self.universe_list()
        for r in self.runners.values():
            for st in list(r.strategies.values()):
                try:
                    coins = set(st.symbols(uni)) | {c for c, m in r.state.positions.items() if m.strategy == st.name}
                    for c in coins:
                        if c in self.market.assets:
                            k = (c, st.interval)
                            need[k] = max(need.get(k, 0), self._window(st) + 5)
                except Exception as e:  # noqa: BLE001
                    r.log.error("策略 %s 品种列表异常: %s", st.name, e)
        # 混合排名需要候选品种的日线
        ema_days = int(((self.settings.get("universe", {}) or {}).get("ranking", {}) or {}).get("ema_days", 5))
        for c, _ in (self.um.last_ranking or [])[:20]:
            need.setdefault((c, "1d"), ema_days * 3)
        return need

    def sync_candles(self, ts: int) -> int:
        """只在有新 K 线收盘时才请求（控制 REST 权重）；检测到新收盘就分发给对应策略。"""
        need = self._needed_series()
        dispatched = 0
        synced = 0
        new_bars = 0
        deadline = time.time() + max(30.0, float(self._engine_cfg().get("poll_seconds", 20)) * 2)
        for (coin, iv), nbars in need.items():
            key = (coin, iv)
            if ts < self._next_sync.get(key, 0):
                continue
            if time.time() > deadline:
                break   # 本轮时间用完，剩余的下一轮继续（避免主循环卡死）
            bar = INTERVAL_MS[iv]
            try:
                self.candles.sync(coin, iv, lookback_bars=max(nbars * 2, 300 if iv != "1d" else nbars))
            except Exception as e:  # noqa: BLE001
                log.warning("K 线同步失败 %s %s: %s", coin, iv, e)
                self._next_sync[key] = ts + 30_000
                continue
            last = self.candles.get(coin, iv, limit=1)
            if not last:
                self._next_sync[key] = ts + min(bar, 60_000)
                continue
            lt = last[-1].t
            nxt = lt + 2 * bar + 2_000
            self._next_sync[key] = nxt if nxt > ts else ts + min(bar, 30_000)
            synced += 1
            prev = self._last_bar.get(key)
            self._last_bar[key] = lt
            if prev is not None and lt > prev:
                new_bars += 1
            if iv == "1d" and key not in self._strategy_keys():
                continue
            fresh = prev is None and ts - (lt + bar) <= max(90_000, 3 * 1000 * float(self._engine_cfg().get("poll_seconds", 20)))
            if fresh:
                new_bars += 1
            if (prev is not None and lt > prev) or fresh:
                dispatched += self._dispatch_bar(coin, iv, nbars, ts)
        if synced:
            log.info("K 线同步：%d 个序列（需跟踪 %d 个），新收盘 %d 根，分发策略调用 %d 次",
                     synced, len(need), new_bars, dispatched)
        return dispatched

    @staticmethod
    def _window(st) -> int:
        """传给 on_bar 的 K 线窗口长度 = max(warmup_bars, lookback_bars)。"""
        w = int(st.warmup_bars())
        lb = getattr(st, "lookback_bars", None)
        if callable(lb):
            try:
                w = max(w, int(lb()))
            except Exception:  # noqa: BLE001
                pass
        return w

    def _strategy_keys(self) -> set[tuple[str, str]]:
        uni = self.universe_list()
        out = set()
        for r in self.runners.values():
            for st in r.strategies.values():
                for c in st.symbols(uni):
                    out.add((c, st.interval))
        return out

    def _dispatch_bar(self, coin: str, iv: str, nbars: int, ts: int) -> int:
        candles = self.candles.get(coin, iv, limit=max(nbars, 50))
        n = 0
        if not candles:
            return 0
        close_ts = candles[-1].t + INTERVAL_MS[iv]   # 与回测一致：now_ms = K 线收盘时刻
        uni = self.universe_list()
        for r in list(self.runners.values()):
            for st in list(r.strategies.values()):
                if st.interval != iv:
                    continue
                held = r.state.get_position(coin)
                if coin not in st.symbols(uni) and not (held and held.strategy == st.name):
                    continue
                if len(candles) < st.warmup_bars():
                    continue
                try:
                    r.on_bar_close(st, coin, candles[-self._window(st):], close_ts)
                    n += 1
                except Exception as e:  # noqa: BLE001
                    r.log.exception("分发 K 线异常 %s %s: %s", st.name, coin, e)
        if n:
            log.debug("新收盘 K 线 %s %s @ %s → %d 个策略实例", coin, iv, candles[-1].t if candles else "-", n)
        return n

    # ---------- 周末策略 ----------
    def _load_eng_state(self) -> dict:
        try:
            return json.loads(self._eng_state_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save_eng_state(self) -> None:
        try:
            atomic_write_json(self._eng_state_path, self.eng_state)
        except OSError as e:
            log.error("保存引擎状态失败: %s", e)

    def weekend_check(self, ts: int) -> None:
        """周五到达 weekend_cutoff_et 后（至周末开盘前）执行一次 reduce/flat；每周每账户只执行一次。"""
        mh = self.settings.get("market_hours", {}) or {}
        policy = str(mh.get("weekend_policy", "keep")).lower()
        if policy not in ("reduce", "flat"):
            return
        dt = datetime.fromtimestamp(ts / 1000, tz=sessions.NY)
        try:
            hh, mm = (int(x) for x in str(mh.get("weekend_cutoff_et", "19:45")).split(":"))
        except ValueError:
            hh, mm = 19, 45
        wd = dt.weekday()
        if wd == 4:
            if (dt.hour, dt.minute) < (hh, mm):
                return
            friday = dt.date()
        elif wd == 5 or (wd == 6 and sessions.session_at(ts) == "closed"):
            friday = (dt - timedelta(days=wd - 4)).date()
        else:
            return
        key = friday.isoformat()
        done = self.eng_state.setdefault("weekend_done", {})
        done_list = set(done.get(key, []))
        changed = False
        for name, r in list(self.runners.items()):
            if name in done_list:
                continue
            if not r.state.positions:
                done_list.add(name)
                changed = True
                continue
            r.log.warning("执行周末策略 %s（周五 %s ET 截止）", policy, mh.get("weekend_cutoff_et", "19:45"))
            if r.weekend_reduce(policy):
                done_list.add(name)
                changed = True
        if changed:
            done[key] = sorted(done_list)
            for k in sorted(done)[:-4]:
                done.pop(k)
            self._save_eng_state()

    # ---------- 状态 ----------
    def status_dict(self) -> dict:
        ts = now_ms()
        return {
            "时间": timeutil.fmt(ts, True),
            "ts": ts,
            "pid": os.getpid(),
            "运行秒数": int(time.time() - self.started_ts),
            "轮次": self.round,
            "单轮耗时ms": round(self.loop_ms),
            "美股时段": sessions.session_at(ts),
            "KILL": self.kill_reason if self.killed else False,
            "实时行情": self.feed.status() if self.feed else "未启用",
            "REST正常": self.rest_ok,
            "时钟漂移秒": self.clock_drift_s,
            "配置版本": self.cfg.version,
            "配置错误": self._cfg_error,
            "品种池": {"当前": list(self.um.active), "仅平仓": sorted(self.um.exit_only),
                     "上次评估": timeutil.fmt(self.um.last_eval_ms, True) if self.um.last_eval_ms else None},
            "账户": {n: r.status() for n, r in self.runners.items()},
            "启动失败账户": list(self._failed),
            "最近错误": list(self.errors)[-5:],
        }

    def write_status(self, stopped: bool = False) -> None:
        try:
            d = self.status_dict()
            d["已停止"] = stopped
            atomic_write_json(self.state_dir / "status.json", d)
        except Exception as e:  # noqa: BLE001
            log.error("写入 status.json 失败: %s", e)

    # ---------- 控制接口门面（供 control_api / CLI 使用） ----------
    def universe_snapshot(self) -> dict:
        with self.lock:
            snap = self.um.snapshot()
            snap["上次评估"] = timeutil.fmt(self.um.last_eval_ms, True) if self.um.last_eval_ms else None
            return snap

    def evaluate_universe(self, reason: str = "手动") -> dict:
        with self.lock:
            self.refresh_market(force=True)
            ch = self.um.evaluate(reason=reason)
        return {"新增": ch.added, "移出": ch.removed, "当前": ch.active}

    def positions(self, account: str | None = None) -> dict:
        out = {}
        for n, r in self.runners.items():
            if account and n != account:
                continue
            ex = {}
            try:
                for c, p in (r.executor.positions() if r.executor else {}).items():
                    ex[c] = {"szi": p.szi, "入场": p.entry_px, "未实现盈亏": p.unrealized_pnl,
                             "强平价": p.liquidation_px, "杠杆": p.leverage}
            except Exception as e:  # noqa: BLE001
                ex = {"错误": str(e)}
            out[n] = {"交易所仓位": ex, "托管": r.status()["托管仓位"]}
        return out

    def manual_trade(self, account: str, **kw) -> dict:
        r = self.runners.get(account)
        if r is None:
            return {"ok": False, "消息": f"账户 {account} 未运行"}
        if "usd" in kw and "size_usd" not in kw:
            kw["size_usd"] = kw.pop("usd")
        try:
            return r.manual_open(**kw)
        except TypeError as e:
            return {"ok": False, "消息": f"参数错误：{e}"}

    def manual_close(self, account: str | None, coin: str | None, all_: bool = False) -> dict:
        targets = [self.runners[account]] if account in self.runners else (
            list(self.runners.values()) if (account in (None, "all", "*") and all_) else [])
        if not targets:
            return {"ok": False, "消息": f"账户 {account} 未运行"}
        res = {r.name: r.manual_close(coin, all_) for r in targets}
        return {"ok": all(v.get("ok") for v in res.values()), "结果": res}

    # ---------- 主循环 ----------
    def _step(self, name: str, fn, *a) -> None:
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001
            log.exception("主循环步骤[%s]异常（已隔离）: %s", name, e)
            self.errors.append(f"{datetime.now():%H:%M:%S} {name}: {e}")

    def loop_once(self) -> None:
        ts = now_ms()
        self._step("KILL检查", self.check_kill)
        self._step("配置热加载", self.reload_config)
        if self._apply_requested:
            self._step("应用配置", self.apply_config)
        self._step("行情刷新", self.refresh_market)
        self._step("时钟检查", self.check_clock)
        if self.market.assets:
            def _uni():
                with self.lock:
                    self.um.maybe_evaluate(ts)
            self._step("品种池评估", _uni)
        if self.feed and not self.feed.is_healthy() and time.time() - self.feed.started_ts > 30:
            self._step("REST价格轮询", self._rest_price_poll)
        if self.market.assets:
            self._step("K线同步", self.sync_candles, ts)
        for r in list(self.runners.values()):
            self._step(f"{r.name}.配对策略", r.evaluate_pairs, ts)
            self._step(f"{r.name}.管理", r.manage, ts)
        coins = set()
        for r in self.runners.values():
            coins |= set(r.state.positions)
        self._step("品种池释放", self.um.release_exit_only, coins)
        self._step("周末策略", self.weekend_check, ts)

    def _install_signals(self) -> None:
        def handler(signum, _frame):
            if self.stop_event.is_set():
                log.warning("再次收到信号，强制退出")
                raise KeyboardInterrupt
            log.warning("收到信号 %s，准备优雅退出（不平仓，交易所止盈止损单保留）", signal.Signals(signum).name)
            self.stop_event.set()
        try:
            signal.signal(signal.SIGINT, handler)
            signal.signal(signal.SIGTERM, handler)
        except ValueError:
            pass  # 非主线程（测试中）

    def startup(self) -> None:
        self._engine_lock = acquire_lock(self.state_dir / "engine.lock")
        log.info("引擎启动：状态目录 %s，API %s", self.state_dir, self.api_url)
        n = 0
        while not self.stop_event.is_set() and not self.refresh_market(force=True):
            n += 1
            wait = min(60, 2 ** n)
            log.error("启动时获取行情失败，%d 秒后重试（第 %d 次）", wait, n)
            self.stop_event.wait(wait)
        self.check_kill()
        with self.lock:
            self.um.maybe_evaluate()
        if self.feed:
            self.feed.start()
        self._tick_thread = threading.Thread(target=self._tick_worker, name="hlq-ticks", daemon=True)
        self._tick_thread.start()
        self.apply_config()
        if self.start_api:
            from .control_api import ControlAPI
            try:
                self.api = ControlAPI.from_settings(self)
                if self.api:
                    self.api.start()
            except Exception as e:  # noqa: BLE001
                log.error("控制 API 启动失败（引擎继续运行）: %s", e)
                self.api = None

    def run(self) -> None:
        self._install_signals()
        try:
            self.startup()
            while not self.stop_event.is_set():
                t0 = time.time()
                self.round += 1
                self.loop_once()
                self.loop_ms = (time.time() - t0) * 1000
                poll = float(self._engine_cfg().get("poll_seconds", 20))
                if self.loop_ms > max(poll * 3, 60) * 1000:
                    log.warning("看门狗：本轮主循环耗时 %.1f 秒，超过阈值（网络缓慢或交易所限速？）", self.loop_ms / 1000)
                self.write_status()
                if self.round <= 2 or self.round % 3 == 0:
                    fs = self.feed.status() if self.feed else {}
                    log.info("心跳：第 %d 轮，耗时 %.1fs，行情%s，账户 %s，时段 %s%s", self.round, self.loop_ms / 1000,
                             "健康" if self.feed_ok() else "不健康", list(self.runners),
                             sessions.session_at(now_ms()), "，KILL 中" if self.killed else "")
                    sample = {c: self.market.live_mids.get(c) for c in list(self.um.active)[:3]}
                    log.info("实时价样本 %s，行情消息 %s 条，tick %s 次", sample, fs.get("消息数"),
                             self.feed.tick_count if self.feed else 0)
                self.stop_event.wait(max(1.0, poll - (time.time() - t0)))
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.stop_event.set()
        log.info("引擎正在退出……")
        if self.api:
            self._safe(self.api.stop)
        if self.feed:
            self._safe(self.feed.stop)
        for r in list(self.runners.values()):
            self._safe(r.shutdown)
        self.write_status(stopped=True)
        if self._engine_lock is not None:
            self._safe(release_lock, self._engine_lock)
            self._engine_lock = None
        log.info("引擎已退出")

    @staticmethod
    def _safe(fn, *a) -> None:
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001
            log.error("退出清理异常: %s", e)
