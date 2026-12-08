"""引擎 / 控制 API / 实时行情 单元测试（标准库 unittest，无网络）。

运行：.venv/bin/python -m unittest tests.test_engine -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from hlq.config import ConfigStore  # noqa: E402
from hlq.control_api import ControlAPI, find_secret_fields  # noqa: E402
from hlq.engine import Engine  # noqa: E402
from hlq.feed import PriceFeed  # noqa: E402
from hlq.market import AssetInfo  # noqa: E402

ZERO = "0x0000000000000000000000000000000000000000"


def _acct(name: str, strategies=None) -> dict:
    return {"name": name, "enabled": True, "dry_run": True, "network": "mainnet",
            "account_address": ZERO, "strategies": strategies or []}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hlq_test_"))
        self.cfg_dir = self.tmp / "config"
        self.cfg_dir.mkdir()
        shutil.copy(ROOT / "config" / "settings.yaml", self.cfg_dir / "settings.yaml")
        shutil.copy(ROOT / "config" / "strategies.yaml", self.cfg_dir / "strategies.yaml")
        self.write_accounts([_acct("a1", ["trend_ema"]), _acct("a2")])
        self.cfg = ConfigStore(self.cfg_dir)
        self.eng = Engine(self.cfg, start_feed=False, start_api=False, state_dir=self.tmp / "state")
        # 注入一个假品种，避免任何网络请求
        m = self.eng.market
        m.assets["xyz:TEST"] = AssetInfo(coin="xyz:TEST", dex="xyz", dex_index=1, index=0, sz_decimals=2,
                                         max_leverage=10, only_isolated=False, collateral=0, mark=100, mid=100,
                                         oracle=100, day_vlm=1e8, impact_bid=99.99, impact_ask=100.01)
        m.last_refresh = time.time()
        m.on_mids({"xyz:TEST": "100"})

    def tearDown(self):
        for r in list(self.eng.runners.values()):
            r.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_accounts(self, accts: list[dict], raw: str | None = None):
        p = self.cfg_dir / "accounts.yaml"
        p.write_text(raw if raw is not None else yaml.safe_dump({"accounts": accts}, allow_unicode=True))
        # 确保 mtime 变化（部分文件系统 mtime 精度为 1 秒）
        t = time.time() + (getattr(self, "_bump", 0) + 2)
        self._bump = getattr(self, "_bump", 0) + 2
        os.utime(p, (t, t))


class TestHotReload(_Base):
    def test_add_remove_accounts(self):
        self.eng.apply_config()
        self.assertEqual(set(self.eng.runners), {"a1", "a2"})
        a2 = self.eng.runners["a2"]
        self.write_accounts([_acct("a2"), _acct("a3")])
        self.eng.reload_config()
        self.assertTrue(self.eng._apply_requested)
        self.eng.apply_config()
        self.assertEqual(set(self.eng.runners), {"a2", "a3"})
        self.assertIs(self.eng.runners["a2"], a2, "未变化的账户不应被重建")
        # 修改 a2 配置 → 只重建 a2
        a3 = self.eng.runners["a3"]
        changed = _acct("a2")
        changed["risk"] = {"max_positions": 2}
        self.write_accounts([changed, _acct("a3")])
        self.eng.reload_config()
        self.eng.apply_config()
        self.assertIsNot(self.eng.runners["a2"], a2)
        self.assertIs(self.eng.runners["a3"], a3)
        self.assertEqual(self.eng.runners["a2"].acct.risk.max_positions, 2)

    def test_invalid_config_keeps_old(self):
        self.eng.apply_config()
        before = set(self.eng.runners)
        self.write_accounts([], raw="accounts: [ {name: bad name!!, dry_run: true}\n  :::")
        self.eng.reload_config()
        self.assertIsNotNone(self.eng._cfg_error)
        self.eng.apply_config()
        self.assertEqual(set(self.eng.runners), before)
        self.assertEqual({a.name for a in self.cfg.accounts()}, before)
        # 校验失败（私钥字段）也保留旧配置
        bad = _acct("a9")
        bad["private_key"] = "0x" + "1" * 64
        self.write_accounts([bad])
        self.eng.reload_config()
        self.assertIn("私钥", self.eng._cfg_error)
        self.assertEqual({a.name for a in self.cfg.accounts()}, before)
        # 修复后恢复
        self.write_accounts([_acct("a1")])
        self.eng.reload_config()
        self.assertIsNone(self.eng._cfg_error)
        self.eng.apply_config()
        self.assertEqual(set(self.eng.runners), {"a1"})


class TestKill(_Base):
    def test_kill_blocks_entries_and_kill_close(self):
        self.eng.apply_config()
        r = self.eng.runners["a2"]
        res = r.manual_open("xyz:TEST", "long", size_usd=200, sl_pct=2, tp_pct=4, leverage=2, force=True)
        self.assertTrue(res["ok"], res)
        self.assertIn("xyz:TEST", r.state.positions)

        self.eng.kill(close=False, reason="测试")
        self.assertTrue(self.eng.killed)
        self.assertIn("KILL", r.entry_block_reason("xyz:TEST", force=True, manual=True))
        res2 = self.eng.runners["a1"].manual_open("xyz:TEST", "long", size_usd=200, sl_pct=2, force=True)
        self.assertFalse(res2["ok"])
        self.assertIn("xyz:TEST", r.state.positions, "KILL 不应平仓")

        # KILL_CLOSE：全部平仓后转为 KILL
        (self.eng.state_dir / "KILL_CLOSE").write_text("x")
        self.eng.check_kill()
        self.assertNotIn("xyz:TEST", r.state.positions)
        self.assertFalse((self.eng.state_dir / "KILL_CLOSE").exists())
        self.assertTrue((self.eng.state_dir / "KILL").exists())
        self.assertTrue(self.eng.killed)

        self.eng.unkill()
        self.assertFalse(self.eng.killed)
        self.assertIsNone(r.entry_block_reason("xyz:TEST", manual=True, force=True))


class TestTrailing(_Base):
    def test_trailing_stop_moves_only_favorably(self):
        self.eng.apply_config()
        r = self.eng.runners["a2"]
        res = r.manual_open("xyz:TEST", "long", size_usd=500, sl=98.0, trail_pct=1.0, leverage=2, force=True)
        self.assertTrue(res["ok"], res)
        mp = r.state.positions["xyz:TEST"]
        sl0 = mp.sl
        r.on_tick("xyz:TEST", 101.0, int(time.time() * 1000))   # 浮盈 < 1R，不动
        self.assertEqual(mp.sl, sl0)
        r.on_tick("xyz:TEST", 103.0, int(time.time() * 1000))   # > 1R，SL = 103 - 1 = 102
        self.assertAlmostEqual(mp.sl, 103.0 - mp.trail_dist, places=6)
        sl1 = mp.sl
        r._last_trail.clear()
        r.on_tick("xyz:TEST", 102.5, int(time.time() * 1000))   # 回撤：不下移
        self.assertEqual(mp.sl, sl1)
        r.on_tick("xyz:TEST", 101.5, int(time.time() * 1000))   # 触发模拟盘止损
        self.assertNotIn("xyz:TEST", r.state.positions)


class TestStopUpdateAndLedger(_Base):
    def test_stop_update_favorable_only_and_ledger(self):
        self.eng.apply_config()
        r = self.eng.runners["a2"]
        res = r.manual_open("xyz:TEST", "long", size_usd=500, sl=97.0, tp=110.0, leverage=2, force=True)
        self.assertTrue(res["ok"], res)
        self.assertIn("xyz:TEST", r.ledger.open, "开仓应写入账本")
        mp = r.state.positions["xyz:TEST"]
        self.assertFalse(r.apply_stop_update(mp, 96.0, "下移应被拒绝"))
        self.assertEqual(mp.sl, 97.0)
        self.assertFalse(r.apply_stop_update(mp, 100.5, "越过当前价应被拒绝"))
        self.assertTrue(r.apply_stop_update(mp, 98.5, "上移"))
        self.assertEqual(mp.sl, 98.5)
        self.assertEqual(r.ledger.open["xyz:TEST"].stop_moves, 1)
        res = r.manual_close("xyz:TEST")
        self.assertTrue(res["ok"], res)
        self.assertNotIn("xyz:TEST", r.ledger.open)
        trades = r.ledger.trades()
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["coin"], "xyz:TEST")


class TestPartialTakeProfit(_Base):
    def test_partial_tp_once_then_breakeven(self):
        self.eng.apply_config()
        r = self.eng.runners["a2"]
        r.acct.profile_cfg = {"take_profit": {"partial_r": 2.0, "partial_frac": 0.5, "breakeven_after": True}}
        res = r.manual_open("xyz:TEST", "long", size_usd=2000, sl=98.0, leverage=2, force=True)
        self.assertTrue(res["ok"], res)
        mp = r.state.positions["xyz:TEST"]
        size0, entry = mp.size, mp.entry_px
        target = entry + 2.0 * mp.initial_risk
        r.on_tick("xyz:TEST", target - 0.05, int(time.time() * 1000))     # 未到 2R
        self.assertAlmostEqual(r.state.positions["xyz:TEST"].size, size0)
        self.eng.market.on_mids({"xyz:TEST": str(target + 0.05)})
        r.on_tick("xyz:TEST", target + 0.05, int(time.time() * 1000))     # 到达 2R → 平一半
        mp = r.state.positions["xyz:TEST"]
        self.assertAlmostEqual(mp.size, size0 - round(size0 * 0.5, 2), places=6)
        self.assertAlmostEqual(mp.sl, entry, places=6)                    # 止损移到保本
        self.assertTrue(mp.meta.get("partial_done"))
        size1 = mp.size
        r.on_tick("xyz:TEST", target + 1.0, int(time.time() * 1000))     # 不重复执行
        self.assertAlmostEqual(r.state.positions["xyz:TEST"].size, size1)
        reasons = [ev for ev in (r.ledger.dir / "events.jsonl").read_text().splitlines() if "分批止盈" in ev]
        self.assertTrue(reasons, "账本应记录分批止盈事件")

    def test_partial_tp_skipped_when_too_small(self):
        self.eng.apply_config()
        r = self.eng.runners["a2"]
        r.acct.profile_cfg = {"take_profit": {"partial_r": 1.0, "partial_frac": 0.33}}
        res = r.manual_open("xyz:TEST", "long", size_usd=25, sl=98.0, leverage=2, force=True)
        self.assertTrue(res["ok"], res)
        mp = r.state.positions["xyz:TEST"]
        size0 = mp.size
        px = mp.entry_px + 1.2 * mp.initial_risk
        self.eng.market.on_mids({"xyz:TEST": str(px)})
        r.on_tick("xyz:TEST", px, int(time.time() * 1000))
        self.assertAlmostEqual(r.state.positions["xyz:TEST"].size, size0)   # 分批后 < $10 → 跳过
        self.assertEqual(r.state.positions["xyz:TEST"].meta.get("partial_done"), "skipped")


class TestControlAPI(_Base):
    def setUp(self):
        super().setUp()
        self.eng.apply_config()
        self.api = ControlAPI(self.eng, "127.0.0.1", 0, "secret-token-xyz")
        self.api.start()
        self.base = f"http://127.0.0.1:{self.api.port}"

    def tearDown(self):
        self.api.stop()
        super().tearDown()

    def call(self, method, path, body=None, token="secret-token-xyz"):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            # 不走系统代理（macOS 系统代理会拦截 127.0.0.1）
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_auth(self):
        self.assertEqual(self.call("GET", "/status", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/status", token="wrong")[0], 401)
        code, body = self.call("GET", "/status")
        self.assertEqual(code, 200)
        self.assertIn("美股时段", body["状态"])

    def test_accounts_never_leak_and_reject_private_key(self):
        os.environ["HLQ_TEST_KEY"] = "0x" + "ab" * 32
        self.cfg.upsert_account({**_acct("withkey"), "secret_env": "HLQ_TEST_KEY"})
        code, body = self.call("GET", "/accounts")
        self.assertEqual(code, 200)
        text = json.dumps(body)
        self.assertNotIn("ab" * 32, text)
        wk = next(a for a in body["账户"] if a["name"] == "withkey")
        self.assertTrue(wk["secret_configured"])

        for bad in ({**_acct("x1"), "private_key": "0x" + "1" * 64},
                    {**_acct("x2"), "secret": "abc"},
                    {**_acct("x3"), "meta": {"note": "1" * 64}},
                    {**_acct("x4"), "mnemonic": "word " * 12}):
            code, body = self.call("POST", "/accounts", bad)
            self.assertEqual(code, 400, bad)
            self.assertIn("私钥", body["消息"])
            self.assertIsNone(self.cfg.get_account(bad["name"]))
        code, body = self.call("POST", "/accounts", {**_acct("ok1"), "secret_env": "HL_KEY_X"})
        self.assertEqual(code, 200, body)
        self.assertIsNotNone(self.cfg.get_account("ok1"))

    def test_kill_and_misc(self):
        self.assertEqual(self.call("POST", "/kill", {})[0], 200)
        self.assertTrue(self.eng.killed)
        self.assertEqual(self.call("POST", "/unkill", {})[0], 200)
        self.assertFalse(self.eng.killed)
        self.assertEqual(self.call("GET", "/nope")[0], 404)
        self.assertEqual(self.call("POST", "/accounts/a2/pause", {})[0], 200)
        self.assertTrue(self.eng.runners["a2"].paused)
        code, body = self.call("POST", "/trade", {"account": "a2", "coin": "xyz:TEST", "side": "long",
                                                  "size_usd": 100, "sl_pct": 2, "force": True})
        self.assertEqual(code, 400)
        self.assertIn("暂停", body["消息"])

    def test_secret_scan(self):
        self.assertEqual(find_secret_fields({"secret_env": "A", "secret_file": "~/k"}), [])
        self.assertTrue(find_secret_fields({"privateKey": "x"}))
        self.assertTrue(find_secret_fields({"a": ["0x" + "f" * 64]}))


# ---------------------------------------------------------------------------
# PriceFeed：模拟断线重连
# ---------------------------------------------------------------------------
class FakeWS:
    def __init__(self, script):
        self.script = list(script)    # 每项："timeout" / "close" / 字典消息 / Exception
        self.sent: list[dict] = []
        self.closed = False

    def settimeout(self, t):
        pass

    def send(self, s):
        self.sent.append(json.loads(s))

    def recv(self):
        import websocket
        if self.closed:
            raise ConnectionError("closed")
        if not self.script:
            time.sleep(0.05)
            raise websocket.WebSocketTimeoutException("timeout")
        x = self.script.pop(0)
        if x == "timeout":
            time.sleep(0.05)
            raise websocket.WebSocketTimeoutException("timeout")
        if x == "close":
            return ""
        if isinstance(x, Exception):
            raise x
        return json.dumps(x)

    def close(self):
        self.closed = True


def mids(dex, d):
    return {"channel": "allMids", "data": {"dex": dex, "mids": d}}


class TestPriceFeed(unittest.TestCase):
    def test_reconnect_and_resubscribe(self):
        sockets = [
            FakeWS([mids("xyz", {"xyz:NVDA": "100"}), ConnectionResetError("网络中断")]),
            FakeWS([mids("xyz", {"xyz:NVDA": "101"}), mids("io", {"io:NVDA": "101.2"})] + ["timeout"] * 100),
        ]
        made = []

        def connect(url, timeout):
            if not sockets:
                raise ConnectionRefusedError("拒绝连接")
            ws = sockets.pop(0)
            made.append(ws)
            return ws

        ticks = []
        f = PriceFeed("wss://x/ws", ["xyz", "io"], connect_fn=connect, max_backoff=0.2, stale_after=30)
        f.add_listener(lambda c, p, t: ticks.append((c, p)))
        f.start()
        deadline = time.time() + 5
        while time.time() < deadline and len(ticks) < 3:
            time.sleep(0.05)
        try:
            self.assertGreaterEqual(f.reconnects, 1)
            self.assertEqual(len(made), 2)
            for ws in made:
                subs = [m["subscription"]["dex"] for m in ws.sent if m.get("method") == "subscribe"]
                self.assertEqual(subs, ["xyz", "io"], "重连后必须重新订阅全部 dex")
            self.assertIn(("xyz:NVDA", 100.0), ticks)
            self.assertIn(("xyz:NVDA", 101.0), ticks)
            self.assertIn(("io:NVDA", 101.2), ticks)
            self.assertTrue(f.is_healthy())
        finally:
            f.stop()
        self.assertFalse(f.connected)

    def test_stale_detection_and_ping(self):
        socks = []

        def connect(url, timeout):
            ws = FakeWS([])     # 永远不发消息
            socks.append(ws)
            return ws

        f = PriceFeed("wss://x/ws", ["xyz"], connect_fn=connect, stale_after=0.4, ping_interval=0.1, max_backoff=0.1)
        f.start()
        deadline = time.time() + 5
        while time.time() < deadline and f.reconnects < 2:
            time.sleep(0.05)
        f.stop()
        self.assertGreaterEqual(f.reconnects, 2, "无消息超时应判定断线并重连")
        self.assertFalse(f.is_healthy())
        self.assertTrue(any(m.get("method") == "ping" for m in socks[0].sent), "应发送心跳 ping")

    def test_callback_exception_isolated(self):
        ws = FakeWS([mids("xyz", {"xyz:A": "1", "xyz:B": "2"})] + ["timeout"] * 50)
        f = PriceFeed("wss://x/ws", ["xyz"], connect_fn=lambda u, t: ws)
        got = []

        def bad(c, p, t):
            if c == "xyz:A":
                raise RuntimeError("回调炸了")
            got.append(c)
        f.add_listener(bad)
        f.start()
        deadline = time.time() + 3
        while time.time() < deadline and not got:
            time.sleep(0.05)
        f.stop()
        self.assertEqual(got, ["xyz:B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
