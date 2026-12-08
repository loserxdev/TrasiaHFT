"""执行层测试：PaperExecutor / RiskManager / reconcile / LiveExecutor（mock SDK）。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

import requests

from hlq.config import AccountConfig, RiskConfig
from hlq.executor_base import ExecutorUnavailable
from hlq.executor_live import LiveExecutor, translate_error
from hlq.executor_paper import PaperExecutor
from hlq.market import AssetInfo
from hlq.risk import RiskManager, RiskRejected
from hlq.state import AccountState, LockHeld, acquire_lock, reconcile
from hlq.types import ExchangePosition, ManagedPosition, OrderResult, Signal

COSTS = {"taker_fee_bps": 5, "slippage_bps": 0, "market_slippage": 0.01}


def mk_asset(coin="xyz:NVDA", **kw) -> AssetInfo:
    d = dict(coin=coin, dex="xyz", dex_index=1, index=0, sz_decimals=3, max_leverage=10, only_isolated=False,
             collateral=0, mark=100.0, mid=100.0, oracle=100.0, impact_bid=99.95, impact_ask=100.05)
    d.update(kw)
    return AssetInfo(**d)


class FakeMarket:
    def __init__(self, prices=None, assets=None):
        self.prices = dict(prices or {"xyz:NVDA": 100.0})
        self.assets = assets or {c: mk_asset(c) for c in self.prices}

    def price(self, coin):
        return self.prices[coin]

    def asset(self, coin):
        return self.assets[coin]


# ---------------------------------------------------------------------------
class TestPaper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = FakeMarket()
        self.ex = PaperExecutor("t", self.m, {**COSTS, "session_slippage_mult": {k: 1 for k in
                                ("regular", "pre", "post", "overnight", "break", "closed")}}, 10000, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_close(self):
        r = self.ex.open_position("xyz:NVDA", True, 10, sl=95, tp=110, leverage=3)
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.avg_px, 100.0)
        self.assertAlmostEqual(self.ex.equity(), 10000 - 0.5)  # 1000 名义 × 5bp
        self.assertEqual(len(self.ex.open_orders()), 2)
        self.m.prices["xyz:NVDA"] = 102
        c = self.ex.close_position("xyz:NVDA")
        self.assertTrue(c.ok)
        self.assertAlmostEqual(c.raw["pnl"], 20 - 1020 * 5 / 1e4)
        self.assertEqual(self.ex.open_orders(), [])
        self.assertEqual(self.ex.positions(), {})

    def test_reject_bad_sl_and_min_notional(self):
        self.assertFalse(self.ex.open_position("xyz:NVDA", True, 10, sl=101, tp=None, leverage=3).ok)
        self.assertFalse(self.ex.open_position("xyz:NVDA", True, 0.05, sl=95, tp=None, leverage=3).ok)

    def test_tp_sl_and_gap(self):
        self.ex.open_position("xyz:NVDA", True, 10, sl=95, tp=110, leverage=3)
        self.assertEqual(self.ex.on_price("xyz:NVDA", 105, 1), [])
        ev = self.ex.on_price("xyz:NVDA", 111, 2)
        self.assertEqual(ev[0]["reason"], "tp")
        self.assertAlmostEqual(ev[0]["px"], 111)
        # 空单 + 跳空越过止损：按当前价成交而非止损价
        self.ex.open_position("xyz:NVDA", False, 10, sl=115, tp=100, leverage=3)
        ev = self.ex.on_price("xyz:NVDA", 120, 3)
        self.assertEqual(ev[0]["reason"], "sl")
        self.assertAlmostEqual(ev[0]["px"], 120)
        self.assertLess(ev[0]["pnl"], -90)
        self.assertEqual(self.ex.open_orders(), [])

    def test_persistence(self):
        self.ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.ex.replace_stop("xyz:NVDA", True, 10, 97, None)
        ex2 = PaperExecutor("t", self.m, COSTS, 999, self.tmp.name)
        self.assertIn("xyz:NVDA", ex2.positions())
        self.assertAlmostEqual(ex2.equity(), self.ex.equity())
        sls = [o for o in ex2.open_orders() if o["tpsl"] == "sl"]
        self.assertEqual(len(sls), 1)
        self.assertEqual(sls[0]["triggerPx"], 97)
        self.assertTrue(Path(self.tmp.name, "paper_t.json").exists())

    def test_session_slippage(self):
        ex = PaperExecutor("s", self.m, {"slippage_bps": 10, "session_slippage_mult": {"regular": 1, "pre": 3,
                           "post": 3, "overnight": 3, "break": 3, "closed": 3}}, 1000, self.tmp.name)
        self.assertGreaterEqual(ex._slip(), 10 / 1e4)


# ---------------------------------------------------------------------------
class TestRisk(unittest.TestCase):
    def setUp(self):
        self.rm = RiskManager()
        self.risk = RiskConfig(risk_per_trade_pct=1, max_leverage=5, max_positions=3,
                               max_notional_per_symbol_usd=100000, max_gross_exposure_x=3)
        self.a = mk_asset()

    def sig(self, entry=100, sl=98, side="long", tp=None):
        return Signal(coin="xyz:NVDA", side=side, entry=entry, sl=sl, tp=tp, strategy="t")

    def test_basic_size(self):
        size, lev = self.rm.size_signal(self.sig(), 10000, self.a, self.risk, 3, {}, session="regular")
        self.assertAlmostEqual(size, 50.0)   # 100 / 2
        self.assertEqual(lev, 3)

    def test_session_multiplier_and_closed(self):
        size, _ = self.rm.size_signal(self.sig(), 10000, self.a, self.risk, 3, {}, session="overnight")
        self.assertAlmostEqual(size, 25.0)
        with self.assertRaises(RiskRejected):
            self.rm.size_signal(self.sig(), 10000, self.a, self.risk, 3, {}, session="closed")

    def test_caps(self):
        r = RiskConfig(risk_per_trade_pct=1, max_leverage=5, max_notional_per_symbol_usd=1000)
        size, _ = self.rm.size_signal(self.sig(), 10000, self.a, r, 3, {}, session="regular")
        self.assertAlmostEqual(size, 10.0)
        r2 = RiskConfig(risk_per_trade_pct=1, max_leverage=5, max_gross_exposure_x=1,
                        max_notional_per_symbol_usd=1e9)
        pos = {"xyz:TSLA": ExchangePosition("xyz:TSLA", 90, 100, margin_used=1000)}
        size, _ = self.rm.size_signal(self.sig(), 10000, self.a, r2, 3, pos, session="regular")
        self.assertAlmostEqual(size, 10.0)   # 敞口剩余 1000

    def test_rejects(self):
        with self.assertRaises(RiskRejected):   # 止损方向错
            self.rm.size_signal(self.sig(sl=101), 10000, self.a, self.risk, 3, {}, session="regular")
        with self.assertRaises(RiskRejected):   # 已有持仓
            self.rm.size_signal(self.sig(), 10000, self.a, self.risk, 3,
                                {"xyz:NVDA": ExchangePosition("xyz:NVDA", 1, 100)}, session="regular")
        with self.assertRaises(RiskRejected):   # 持仓数上限
            pos = {f"c{i}": ExchangePosition(f"c{i}", 1, 10) for i in range(3)}
            self.rm.size_signal(self.sig(), 10000, self.a, self.risk, 3, pos, session="regular")
        with self.assertRaises(RiskRejected):   # 名义不足 $10
            self.rm.size_signal(self.sig(), 10, self.a, self.risk, 3, {}, session="regular")
        with self.assertRaises(RiskRejected):   # 权益 0
            self.rm.size_signal(self.sig(), 0, self.a, self.risk, 3, {}, session="regular")

    def test_liq_lowers_leverage(self):
        a = mk_asset(max_leverage=10)
        # 止损 15%：5x 预估强平距离约 15.8% → 不满足安全系数 → 降杠杆
        size, lev = self.rm.size_signal(self.sig(sl=85), 10000, a, self.risk, 5, {}, session="regular")
        self.assertLess(lev, 5)
        self.assertGreater(self.rm.est_liq_distance_frac(lev, a, True) * 0.8, 0.15)
        with self.assertRaises(RiskRejected):   # 止损 90% 不可能
            self.rm.size_signal(self.sig(sl=5), 10000, a, self.risk, 5, {}, session="regular")

    def test_market_guard(self):
        now = 1_700_000_000_000
        ok_px = [(now - 30_000, 100), (now - 1000, 100.2)]
        self.assertIsNone(self.rm.market_guard(self.a, ok_px, now_ms=now, session="regular"))
        wide = mk_asset(impact_bid=99, impact_ask=101)
        self.assertIn("价差", self.rm.market_guard(wide, ok_px, now_ms=now, session="regular"))
        dev = mk_asset(mark=103, oracle=100)
        self.assertIn("预言机", self.rm.market_guard(dev, ok_px, now_ms=now, session="regular"))
        self.assertIn("波动", self.rm.market_guard(self.a, [(now - 20_000, 100), (now, 103)], now_ms=now,
                                                   session="regular"))
        self.assertIn("陈旧", self.rm.market_guard(self.a, [(now - 600_000, 100)], now_ms=now, session="regular"))
        self.assertIn("禁止", self.rm.market_guard(self.a, ok_px, now_ms=now, session="break"))
        # overnight 更严：1.2% 波动 regular 允许，overnight 拒绝
        mv = [(now - 20_000, 100), (now, 101.2)]
        self.assertIsNone(self.rm.market_guard(self.a, mv, now_ms=now, session="regular"))
        self.assertIsNotNone(self.rm.market_guard(self.a, mv, now_ms=now, session="overnight"))

    def test_daily_and_errors(self):
        with tempfile.TemporaryDirectory() as d:
            st = AccountState("a", d)
            day1 = 1_700_000_000_000
            self.assertIsNone(self.rm.update_daily(st, 10000, self.risk, now_ms=day1))
            self.assertIsNotNone(self.rm.update_daily(st, 9600, RiskConfig(daily_loss_limit_pct=3), now_ms=day1))
            self.assertIsNotNone(self.rm.can_open(st, day1))
            self.rm.update_daily(st, 9600, self.risk, now_ms=day1 + 86_400_000)   # 新的一天自动解除
            self.assertIsNone(self.rm.can_open(st, day1 + 86_400_000))
            t = day1 + 86_400_000
            for i in range(4):
                self.assertIsNone(self.rm.record_order_result(st, False, t))
            self.assertIsNotNone(self.rm.record_order_result(st, False, t))
            self.assertIn("暂停", self.rm.can_open(st, t + 1000))
            self.assertIsNone(self.rm.can_open(st, t + 16 * 60_000))


# ---------------------------------------------------------------------------
class MockExec:
    def __init__(self, protect_ok=True, close_ok=True):
        self.protect_ok, self.close_ok = protect_ok, close_ok
        self.calls = []

    def ensure_protection(self, coin, is_long, size, sl, tp):
        self.calls.append(("ensure", coin, is_long, size, sl))
        if self.protect_ok:
            return OrderResult(ok=True, sl_oid=77, raw={"placed": ["sl"]})
        return OrderResult(ok=False, error="mock 失败")

    def close_position(self, coin, size=None, reason=""):
        self.calls.append(("close", coin))
        return OrderResult(ok=self.close_ok, filled_sz=1, avg_px=100)

    def cancel_all(self, coin=None):
        self.calls.append(("cancel", coin))


class TestReconcile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = AccountState("acc", self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def mp(self, coin="xyz:NVDA", size=10.0, side="long"):
        return ManagedPosition(coin=coin, side=side, size=size, entry_px=100, sl=95, tp=110, strategy="s",
                               opened_ms=1)

    def test_orphan(self):
        ex = MockExec()
        ev = reconcile(self.st, {"xyz:TSLA": ExchangePosition("xyz:TSLA", -2, 200)}, [], ex, default_sl_pct=3)
        mp = self.st.get_position("xyz:TSLA")
        self.assertIsNotNone(mp)
        self.assertEqual(mp.side, "short")
        self.assertAlmostEqual(mp.sl, 206)
        self.assertEqual(ex.calls[0][:4], ("ensure", "xyz:TSLA", False, 2))
        self.assertTrue(any("孤儿" in e for e in ev))

    def test_orphan_adopts_existing_sl(self):
        orders = [{"coin": "xyz:TSLA", "oid": 5, "side": "A", "sz": 2, "isTrigger": True, "triggerPx": 190,
                   "orderType": "Stop Market", "reduceOnly": True}]
        reconcile(self.st, {"xyz:TSLA": ExchangePosition("xyz:TSLA", 2, 200)}, orders, MockExec())
        self.assertEqual(self.st.get_position("xyz:TSLA").sl, 190)

    def test_closed_on_exchange(self):
        self.st.add_position(self.mp())
        ev = reconcile(self.st, {}, [], MockExec(), price_fn=lambda c: 95.0)
        self.assertIsNone(self.st.get_position("xyz:NVDA"))
        rows = self.st.read_trades()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["pnl"]), -50)
        self.assertTrue(any("已不存在" in e for e in ev))

    def test_size_mismatch(self):
        self.st.add_position(self.mp(size=10))
        ex = MockExec()
        ev = reconcile(self.st, {"xyz:NVDA": ExchangePosition("xyz:NVDA", 6, 100)}, [], ex)
        self.assertEqual(self.st.get_position("xyz:NVDA").size, 6)
        self.assertEqual(ex.calls[0][3], 6)
        self.assertTrue(any("不一致" in e for e in ev))

    def test_protect_fail_closes_and_stale_orders(self):
        ex = MockExec(protect_ok=False)
        orders = [{"coin": "xyz:AMD", "oid": 9, "side": "A", "sz": 1, "isTrigger": True, "triggerPx": 90,
                   "orderType": "Stop Market", "reduceOnly": True}]
        reconcile(self.st, {"xyz:TSLA": ExchangePosition("xyz:TSLA", 1, 200)}, orders, ex)
        self.assertIn(("close", "xyz:TSLA"), ex.calls)
        self.assertIn(("cancel", "xyz:AMD"), ex.calls)
        self.assertIsNone(self.st.get_position("xyz:TSLA"))

    def test_state_roundtrip_and_lock(self):
        self.st.add_position(self.mp())
        self.st.halt("测试")
        st2 = AccountState("acc", self.tmp.name)
        self.assertTrue(st2.halted)
        self.assertEqual(st2.get_position("xyz:NVDA").sl, 95)
        lp = os.path.join(self.tmp.name, "acc.lock")
        f = acquire_lock(lp)
        # 同进程另开一个文件描述符也会因 flock 冲突失败
        with self.assertRaises(LockHeld):
            acquire_lock(lp)
        f.close()
        acquire_lock(lp).close()


# ---------------------------------------------------------------------------
class FakeInfo:
    def __init__(self):
        self.order_status = {}      # cloid raw -> response
        self.positions = {}         # coin -> szi
        self.orders = []
        self.queries = 0

    def query_order_by_cloid(self, user, cloid):
        self.queries += 1
        return self.order_status.get(cloid.to_raw(), {"status": "unknownOid"})

    def user_state(self, addr, dex=""):
        aps = [{"position": {"coin": c, "szi": str(s), "entryPx": "100", "unrealizedPnl": "0",
                             "leverage": {"value": 3}, "marginUsed": "10"}}
               for c, s in self.positions.items() if (c.split(":")[0] if ":" in c else "") == dex]
        return {"assetPositions": aps, "marginSummary": {"accountValue": "500" if dex == "xyz" else "100"}}

    def frontend_open_orders(self, addr, dex=""):
        return [o for o in self.orders if (o["coin"].split(":")[0] if ":" in o["coin"] else "") == dex]

    def user_fills_by_time(self, addr, start):
        return []

    def query_user_abstraction_state(self, addr):
        return "default"


class FakeExchange:
    """按脚本返回 bulk_orders 结果：列表元素为 dict（响应）或 Exception（抛出）。"""

    def __init__(self, script):
        self.info = FakeInfo()
        self.script = list(script)
        self.sent = []
        self.cancels = []
        self.expires = []

    def set_expires_after(self, t):
        self.expires.append(t)

    def update_leverage(self, lev, coin, is_cross=True):
        return {"status": "ok", "response": {"type": "default"}}

    def bulk_orders(self, reqs, builder=None, grouping="na"):
        self.sent.append((reqs, grouping))
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, dict):
            item = item(reqs)
        if isinstance(item, Exception):
            raise item
        # 成交后同步仓位
        resp = item.get("response") if isinstance(item, dict) else None
        st = resp.get("data", {}).get("statuses", [{}])[0] if isinstance(resp, dict) else {}
        if isinstance(st, dict) and "filled" in st:
            r = reqs[0]
            sgn = 1 if r["is_buy"] else -1
            self.info.positions[r["coin"]] = self.info.positions.get(r["coin"], 0) + sgn * float(st["filled"]["totalSz"])
            if abs(self.info.positions[r["coin"]]) < 1e-12:
                self.info.positions.pop(r["coin"])
        return item

    def bulk_cancel(self, reqs):
        self.cancels.append(reqs)
        return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * len(reqs)}}}


def ok_status(st):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [st]}}}


def filled(sz, px=100.0, oid=1):
    return ok_status({"filled": {"totalSz": str(sz), "avgPx": str(px), "oid": oid}})


def resting(oid):
    return ok_status({"resting": {"oid": oid}})


def err(msg):
    return ok_status({"error": msg})


class TestLive(unittest.TestCase):
    def mk(self, script):
        fx = FakeExchange(script)
        acct = AccountConfig(name="L", account_address="0x" + "1" * 40, network="testnet")
        ex = LiveExecutor(acct, FakeMarket(), COSTS, ["xyz"], exchange=fx, expires_ms=50,
                          resolve_grace_ms=10, resolve_hard_ms=200, poll_interval=0.01)
        ex._sleep = lambda s: time.sleep(min(s, 0.02))
        return ex, fx

    def test_happy_path_positionTpsl(self):
        ex, fx = self.mk([filled(10), resting(11), resting(12)])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=110, leverage=3)
        self.assertTrue(r.ok, r.error)
        self.assertEqual((r.sl_oid, r.tp_oid), (11, 12))
        self.assertEqual(fx.sent[1][1], "positionTpsl")
        sl_req = fx.sent[1][0][0]
        self.assertTrue(sl_req["reduce_only"])
        self.assertEqual(sl_req["order_type"]["trigger"]["tpsl"], "sl")
        self.assertIsNotNone(sl_req["cloid"])
        self.assertTrue(all(t is None or t > 0 for t in fx.expires))
        self.assertTrue(any(t for t in fx.expires))   # 设置了 expiresAfter

    def test_waiting_for_trigger_delayed_index(self):
        """主网实测回归：止损单返回 "waitingForTrigger"，orderStatus 约 1 秒后才能查到 → 应轮询确认，不误判失败、不重复挂单。"""
        ex, fx = self.mk([filled(10), ok_status("waitingForTrigger"), ok_status("waitingForTrigger")])
        calls = {"n": 0}

        def delayed(user, cloid):
            calls["n"] += 1
            if calls["n"] < 3:
                return {"status": "unknownOid"}
            return {"status": "order", "order": {"order": {"oid": 777}}}
        fx.info.query_order_by_cloid = delayed
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=110, leverage=3)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.sl_oid, 777)
        sl_reqs = [q for q, _g in fx.sent if q[0].get("order_type", {}).get("trigger", {}).get("tpsl") == "sl"]
        self.assertEqual(len(sl_reqs), 1)            # 没有重复挂止损

    def test_waiting_for_trigger_found_in_open_orders(self):
        ex, fx = self.mk([filled(10), ok_status("waitingForTrigger")])

        def place_hook(reqs):
            fx.info.orders.append({"coin": "xyz:NVDA", "oid": 888, "isTrigger": True, "orderType": "Stop Market",
                                   "triggerPx": "95", "sz": "10", "side": "A", "reduceOnly": True,
                                   "cloid": reqs[0]["cloid"].to_raw()})
            return ok_status("waitingForTrigger")
        fx.script = [place_hook]
        fx.info.query_order_by_cloid = lambda u, c: {"status": "unknownOid"}
        fx.info.positions["xyz:NVDA"] = 10
        # 先单独测试 _place_trigger（入场已完成）
        oid, e = ex._place_trigger("xyz:NVDA", True, 10, 95, "sl", 2)
        self.assertEqual((oid, e), (888, None))

    def test_waiting_for_trigger_unconfirmed_no_retry(self):
        ex, fx = self.mk([ok_status("waitingForTrigger")])
        ex.trigger_confirm_s = 0.05
        oid, e = ex._place_trigger("xyz:NVDA", True, 10, 95, "sl", 2)
        self.assertIsNone(oid)
        self.assertIn("无法确认订单号", e)
        self.assertEqual(len(fx.sent), 1)            # 已被接受的单不重试

    def test_partial_fill_uses_actual_size(self):
        ex, fx = self.mk([filled(4), resting(11)])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertTrue(r.ok)
        self.assertEqual(r.filled_sz, 4)
        self.assertEqual(fx.sent[1][0][0]["sz"], 4)

    def test_sl_fail_then_close(self):
        bad = err("Invalid TP/SL price.")
        ex, fx = self.mk([filled(10), bad, bad, bad, filled(10, 99, oid=5)])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=110, leverage=3)
        self.assertFalse(r.ok)
        self.assertIn("止损挂单失败", r.error)
        self.assertIn("已市价平仓", r.error)
        self.assertEqual(len(fx.sent), 5)              # 入场 + 3 次 SL + 平仓
        close_req = fx.sent[4][0][0]
        self.assertTrue(close_req["reduce_only"])
        self.assertFalse(close_req["is_buy"])
        self.assertEqual(fx.sent[3][1], "na")          # 最后一次兜底 grouping
        self.assertNotIn("xyz:NVDA", fx.info.positions)

    def test_timeout_resolved_by_cloid_no_resend(self):
        holder = {}

        def timeout_but_filled(reqs):
            cl = reqs[0]["cloid"].to_raw()
            holder["cloid"] = cl
            fx.info.positions["xyz:NVDA"] = 10.0
            fx.info.order_status[cl] = {"status": "order", "order": {"order": {
                "oid": 42, "origSz": "10", "sz": "0", "limitPx": "101", "isTrigger": False}, "status": "filled"}}
            return requests.Timeout("读取超时")

        ex, fx = self.mk([timeout_but_filled, resting(11)])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.oid, 42)
        self.assertEqual(r.filled_sz, 10)
        entries = [s for s in fx.sent if not s[0][0]["reduce_only"]]
        self.assertEqual(len(entries), 1)              # 没有重复开仓
        self.assertGreaterEqual(fx.info.queries, 1)

    def test_timeout_not_executed_gives_up(self):
        ex, fx = self.mk([requests.ConnectionError("断线")])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertFalse(r.ok)
        self.assertIn("确认未成交", r.error)
        self.assertEqual(len(fx.sent), 1)

    def test_error_classification(self):
        from hyperliquid.utils.error import ClientError, ServerError
        ex, fx = self.mk([err("Insufficient margin to place order. asset=110000")])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertFalse(r.ok)
        self.assertIn("保证金不足", r.error)
        self.assertIn("原文", r.error)
        ex, fx = self.mk([ClientError(429, None, "rate limited", None)])
        with self.assertRaises(ExecutorUnavailable):
            ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        ex, fx = self.mk([{"status": "err", "response": "User or API Wallet 0xabc does not exist."}])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertIn("不存在", r.error)
        # 5xx 视为结果未知 → 查询 cloid → 未执行 → 放弃
        ex, fx = self.mk([ServerError(502, "bad gateway")])
        r = ex.open_position("xyz:NVDA", True, 10, sl=95, tp=None, leverage=3)
        self.assertFalse(r.ok)
        self.assertIn("确认未成交", r.error)
        for msg, key in [("Order must have minimum value of $10.", "$10"),
                         ("Order would increase open interest while open interest is capped", "OI"),
                         ("Order price too far from oracle", "预言机"),
                         ("Reduce only order would increase position.", "只减仓")]:
            self.assertIn(key, translate_error(msg))
        self.assertFalse(ex.open_position("xyz:NVDA", True, 0.01, sl=95, tp=None, leverage=3).ok)  # <$10

    def test_info_network_error_unavailable(self):
        ex, fx = self.mk([])

        def boom(*a):
            raise requests.ConnectionError("x")
        fx.info.user_state = boom
        with self.assertRaises(ExecutorUnavailable):
            ex.equity()

    def test_equity_positions_orders(self):
        ex, fx = self.mk([])
        fx.info.positions = {"xyz:NVDA": 2.0}
        fx.info.orders = [{"coin": "xyz:NVDA", "oid": 3, "side": "A", "sz": "2", "isTrigger": True,
                           "triggerPx": "95", "orderType": "Stop Market", "reduceOnly": True},
                          {"coin": "@107", "oid": 4, "side": "B", "sz": "1"}]
        self.assertEqual(ex.equity(), 600)
        self.assertEqual(ex.positions()["xyz:NVDA"].szi, 2.0)
        oo = ex.open_orders()
        self.assertEqual(len(oo), 1)
        self.assertTrue(oo[0]["isTrigger"])

    def test_replace_stop_and_ensure(self):
        ex, fx = self.mk([resting(21)])
        r = ex.replace_stop("xyz:NVDA", True, 2, 97, old_oid=3)
        self.assertTrue(r.ok)
        self.assertEqual(r.sl_oid, 21)
        self.assertEqual(fx.cancels[0][0]["oid"], 3)    # 先挂新后撤旧
        ex, fx = self.mk([resting(31)])
        fx.info.positions = {"xyz:NVDA": 2.0}
        fx.info.orders = [{"coin": "xyz:NVDA", "oid": 3, "side": "A", "sz": "1", "isTrigger": True,
                           "triggerPx": "95", "orderType": "Stop Market", "reduceOnly": True}]
        r = ex.ensure_protection("xyz:NVDA", True, 2, 95, None)   # 覆盖不足 → 补挂全量并撤旧
        self.assertTrue(r.ok)
        self.assertEqual(r.sl_oid, 31)
        self.assertEqual(fx.sent[0][0][0]["sz"], 2)
        self.assertEqual(fx.cancels[0][0]["oid"], 3)

    def test_close_escalates_slippage(self):
        ex, fx = self.mk([err("Order could not immediately match against any resting orders."),
                          filled(2, 98, oid=8)])
        fx.info.positions = {"xyz:NVDA": 2.0}
        r = ex.close_position("xyz:NVDA", reason="测试")
        self.assertTrue(r.ok, r.error)
        p1, p2 = fx.sent[0][0][0]["limit_px"], fx.sent[1][0][0]["limit_px"]
        self.assertLess(p2, p1)                        # 第二次滑点更大（卖单价格更低）


if __name__ == "__main__":
    unittest.main()
