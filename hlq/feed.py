"""实时价格源：自实现的 WebSocket allMids 订阅（支持多个 HIP-3 dex）。

为什么不用 SDK 的 WebsocketManager：它对 allMids 的订阅标识不区分 dex，
同时订阅 xyz / io 等多个 dex 时回调会互相覆盖。

实测消息格式（2026-12，mainnet）：
    订阅  {"method":"subscribe","subscription":{"type":"allMids","dex":"xyz"}}
    确认  {"channel":"subscriptionResponse","data":{...}}
    推送  {"channel":"allMids","data":{"dex":"xyz","mids":{"xyz:NVDA":"131.59", ...}}}
    心跳  {"method":"ping"}  →  {"channel":"pong"}
coin 键已带 "xyz:" 前缀，与 meta.universe 中的 name 一致，可直接使用；
主 dex（dex=""）的键不带前缀（如 "BTC"）。休市时段约 7~12 秒推送一次。

容灾：
- 每 ping_interval 秒发送一次 ping（服务器 60 秒无消息会断开连接）；
- 超过 stale_after 秒没有收到任何消息（含 pong）视为断线，主动关闭重连；
- 指数退避 + 抖动重连（上限 max_backoff 秒），重连后自动重新订阅全部 dex；
- 回调异常被隔离，不会影响接收线程。
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
from typing import Callable

import websocket  # websocket-client（SDK 依赖自带）

log = logging.getLogger("hlq.feed")

TickCallback = Callable[[str, float, int], None]


def ws_url_from_api(api_url: str) -> str:
    """https://api.hyperliquid.xyz → wss://api.hyperliquid.xyz/ws"""
    u = api_url.rstrip("/")
    if u.startswith("https://"):
        u = "wss://" + u[len("https://"):]
    elif u.startswith("http://"):
        u = "ws://" + u[len("http://"):]
    return u + "/ws"


class PriceFeed:
    def __init__(self, ws_url: str, dexs: list[str], market=None, *,
                 ping_interval: float = 30.0, stale_after: float = 75.0,
                 max_backoff: float = 60.0, connect_timeout: float = 10.0,
                 connect_fn: Callable[..., object] | None = None):
        self.ws_url = ws_url
        self.market = market
        self.ping_interval = ping_interval
        self.stale_after = stale_after
        self.max_backoff = max_backoff
        self.connect_timeout = connect_timeout
        self._connect_fn = connect_fn or (lambda url, timeout: websocket.create_connection(url, timeout=timeout))
        self._dexs: list[str] = list(dict.fromkeys(dexs))
        self._subscribed: set[str] = set()
        self._callbacks: list[TickCallback] = []
        self._ws = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_px: dict[str, float] = {}
        # 状态 / 统计
        self.connected = False
        self.last_msg_ts = 0.0
        self.last_data_ts: dict[str, float] = {}
        self.last_ping_ts = 0.0
        self.reconnects = 0
        self.msg_count = 0
        self.tick_count = 0
        self.last_error: str | None = None
        self.started_ts = 0.0

    # ---------- 对外接口 ----------
    def add_listener(self, cb: TickCallback) -> None:
        """注册 on_tick(coin, px, ts_ms) 回调（只在价格变化时调用）。"""
        self._callbacks.append(cb)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self.started_ts = time.time()
        self._thread = threading.Thread(target=self._run, name="hlq-feed", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """优雅退出：设置停止标志并关闭连接，等待线程结束。"""
        self._stop.set()
        self._close_ws()
        if self._thread:
            self._thread.join(timeout)
        log.info("实时行情已停止（累计重连 %d 次，消息 %d 条）", self.reconnects, self.msg_count)

    def set_dexs(self, dexs: list[str]) -> None:
        """运行中更新订阅的 dex 列表（热加载时调用）。"""
        new = list(dict.fromkeys(dexs))
        if new == self._dexs:
            return
        old = set(self._dexs)
        self._dexs = new
        if not self.connected:
            return
        for d in set(new) - old:
            self._subscribe(d)
        for d in old - set(new):
            self._send({"method": "unsubscribe", "subscription": {"type": "allMids", "dex": d}})
            self._subscribed.discard(d)

    @property
    def dexs(self) -> list[str]:
        return list(self._dexs)

    def last_msg_age(self) -> float:
        """距上一条消息（含 pong）的秒数；从未收到消息返回 inf。"""
        return time.time() - self.last_msg_ts if self.last_msg_ts else float("inf")

    def data_age(self, dex: str) -> float:
        ts = self.last_data_ts.get(dex)
        return time.time() - ts if ts else float("inf")

    def is_healthy(self) -> bool:
        """已连接、最近 stale_after 秒内有消息、且至少收到过一次行情。"""
        return (self.connected and self.last_msg_age() < self.stale_after
                and any(self.data_age(d) < self.stale_after * 2 for d in self._dexs))

    def status(self) -> dict:
        return {
            "已连接": self.connected,
            "健康": self.is_healthy(),
            "距上条消息秒": round(self.last_msg_age(), 1) if self.last_msg_ts else None,
            "各dex行情延迟秒": {d: (round(self.data_age(d), 1) if d in self.last_data_ts else None) for d in self._dexs},
            "重连次数": self.reconnects,
            "消息数": self.msg_count,
            "最近错误": self.last_error,
        }

    # ---------- 内部 ----------
    def _send(self, obj: dict) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            with self._send_lock:
                ws.send(json.dumps(obj))
            return True
        except Exception as e:  # noqa: BLE001
            self.last_error = f"发送失败: {e}"
            log.warning("WebSocket 发送失败: %s", e)
            return False

    def _subscribe(self, dex: str) -> None:
        if self._send({"method": "subscribe", "subscription": {"type": "allMids", "dex": dex}}):
            self._subscribed.add(dex)

    def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        self.connected = False
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                ws = self._connect_fn(self.ws_url, self.connect_timeout)
                try:
                    ws.settimeout(1.0)
                except Exception:  # noqa: BLE001
                    pass
                self._ws = ws
                self.connected = True
                self.last_msg_ts = time.time()
                self.last_ping_ts = time.time()
                self._subscribed.clear()
                for d in list(self._dexs):
                    self._subscribe(d)
                if attempt or self.reconnects:
                    log.info("实时行情已重新连接并重新订阅 %s", self._dexs)
                else:
                    log.info("实时行情已连接 %s，订阅 allMids: %s", self.ws_url, self._dexs)
                self._loop(ws)
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e) or e.__class__.__name__
                if not self._stop.is_set():
                    log.warning("实时行情连接异常: %s", self.last_error)
            finally:
                had_conn = self.connected
                self._close_ws()
            if self._stop.is_set():
                break
            if had_conn and self.last_data_ts:
                attempt = 0  # 曾经正常收数，从短退避开始
            delay = min(self.max_backoff, 2 ** attempt) * (0.5 + random.random() * 0.5)
            delay = max(0.5, delay)
            attempt = min(attempt + 1, 10)
            self.reconnects += 1
            log.warning("实时行情 %.1f 秒后重连（第 %d 次重连）", delay, self.reconnects)
            self._stop.wait(delay)

    def _loop(self, ws) -> None:
        while not self._stop.is_set():
            now = time.time()
            if now - self.last_ping_ts >= self.ping_interval:
                self.last_ping_ts = now
                if not self._send({"method": "ping"}):
                    raise ConnectionError("心跳发送失败")
            if now - self.last_msg_ts > self.stale_after:
                raise TimeoutError(f"{self.stale_after:g} 秒未收到任何消息，判定断线")
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except TimeoutError:
                continue
            if raw is None or raw == "":
                # 对端关闭
                raise ConnectionError("服务器关闭了连接")
            self.last_msg_ts = time.time()
            self.msg_count += 1
            self._handle(raw)

    def _handle(self, raw) -> None:
        try:
            msg = json.loads(raw)
        except (TypeError, ValueError):
            return
        ch = msg.get("channel")
        if ch == "allMids":
            data = msg.get("data") or {}
            mids = data.get("mids") or {}
            dex = data.get("dex", "")
            self.last_data_ts[dex] = time.time()
            self._dispatch(mids)
        elif ch == "error":
            self.last_error = str(msg.get("data"))
            log.warning("WebSocket 服务器返回错误: %s", msg.get("data"))
        # pong / subscriptionResponse 仅用于保活

    def _dispatch(self, mids: dict) -> None:
        if self.market is not None:
            try:
                self.market.on_mids(mids)
            except Exception as e:  # noqa: BLE001
                log.error("market.on_mids 异常: %s", e)
        if not self._callbacks:
            return
        ts_ms = int(time.time() * 1000)
        for coin, v in mids.items():
            try:
                px = float(v)
            except (TypeError, ValueError):
                continue
            if self._last_px.get(coin) == px:
                continue
            self._last_px[coin] = px
            self.tick_count += 1
            for cb in self._callbacks:
                try:
                    cb(coin, px, ts_ms)
                except Exception as e:  # noqa: BLE001
                    log.exception("行情回调异常(%s): %s", coin, e)
