"""本地控制 API（标准库 ThreadingHTTPServer，JSON，中文消息）。

- 默认只绑定 127.0.0.1；所有接口都需要 `Authorization: Bearer <token>`，
  token 来自环境变量 settings.control_api.token_env（未设置则拒绝启动 API）。
- 配置类接口通过 ConfigStore 原子写回 YAML → 引擎下一轮热加载生效。
- 绝不返回私钥；请求中出现私钥类字段 / 疑似私钥的值直接拒绝（只接受 secret_env / secret_file 引用）。
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Engine

log = logging.getLogger("hlq.api")

HEX_KEY_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
ALLOWED_SECRET_FIELDS = {"secret_env", "secret_file"}
FORBIDDEN_KEY_PARTS = ("private", "privkey", "mnemonic", "seed", "secret", "apikey", "api_key")
FORBIDDEN_EXACT = {"key", "pk", "sk", "wallet_key"}
MAX_BODY = 256 * 1024


def find_secret_fields(obj: Any, path: str = "") -> list[str]:
    """递归查找请求体中的私钥类字段或疑似私钥的值，返回问题路径列表。"""
    bad: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            p = f"{path}.{k}" if path else str(k)
            if kl not in ALLOWED_SECRET_FIELDS and (kl in FORBIDDEN_EXACT or any(s in kl for s in FORBIDDEN_KEY_PARTS)):
                bad.append(p)
            bad += find_secret_fields(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad += find_secret_fields(v, f"{path}[{i}]")
    elif isinstance(obj, str) and HEX_KEY_RE.match(obj.strip()):
        bad.append(path or "<值>")
    return bad


class ApiError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg


class _Handler(BaseHTTPRequestHandler):
    server_version = "hlq-control/1.0"
    api: "ControlAPI"  # 由 ControlAPI 注入

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):  # noqa: A003
        log.debug("API %s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self) -> bool:
        h = self.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return False
        return hmac.compare_digest(h[7:].strip().encode(), self.api.token.encode())

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ApiError(413, "请求体过大")
        if n == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "请求体不是合法 JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        bad = find_secret_fields(data)
        if bad:
            log.warning("控制 API 拒绝了包含私钥类字段的请求: %s", bad)
            raise ApiError(400, f"禁止通过 API 传输私钥，请改用 secret_env / secret_file 引用。问题字段: {bad}")
        return data

    def _dispatch(self, method: str) -> None:
        try:
            if not self._auth_ok():
                raise ApiError(401, "未授权：需要有效的 Bearer token")
            u = urlparse(self.path)
            parts = [p for p in u.path.split("/") if p]
            query = {k: v[-1] for k, v in parse_qs(u.query).items()}
            body = self._body() if method in ("POST", "PATCH", "PUT", "DELETE") else {}
            status, payload = self.api.route(method, parts, query, body)
            self._send(status, payload)
        except ApiError as e:
            self._send(e.status, {"ok": False, "消息": e.msg})
        except Exception as e:  # noqa: BLE001
            log.exception("控制 API 内部错误: %s", e)
            self._send(500, {"ok": False, "消息": f"内部错误: {e}"})

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_PATCH(self):  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self):  # noqa: N802
        self._dispatch("DELETE")


class ControlAPI:
    def __init__(self, engine: "Engine", host: str, port: int, token: str):
        self.engine = engine
        self.cfg = engine.cfg
        self.host, self.port, self.token = host, int(port), token
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    @classmethod
    def from_settings(cls, engine: "Engine") -> "ControlAPI | None":
        c = engine.cfg.settings.get("control_api", {}) or {}
        if not c.get("enabled", True):
            log.info("控制 API 未启用（settings.control_api.enabled=false）")
            return None
        env = c.get("token_env", "HLQ_API_TOKEN")
        token = os.environ.get(env, "")
        if not token or token in ("change-me",) or len(token) < 8:
            log.warning("控制 API 未启动：环境变量 %s 未设置或过弱（至少 8 位且不能是 change-me）", env)
            return None
        return cls(engine, c.get("host", "127.0.0.1"), int(c.get("port", 18787)), token)

    def start(self) -> None:
        handler = type("Handler", (_Handler,), {"api": self})
        self.httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="hlq-api", daemon=True)
        self.thread.start()
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            log.warning("控制 API 绑定在非本机地址 %s，请确保有防火墙/反向代理 TLS 保护", self.host)
        log.info("控制 API 已启动：http://%s:%d", self.host, self.port)

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            log.info("控制 API 已停止")

    # ---------- 路由 ----------
    def route(self, method: str, p: list[str], q: dict, body: dict) -> tuple[int, dict]:
        e = self.engine
        n = len(p)
        if method == "GET" and p == ["status"]:
            return 200, {"ok": True, "状态": e.status_dict()}
        if p == ["universe"] and method == "GET":
            return 200, {"ok": True, "品种池": e.universe_snapshot()}
        if p == ["universe", "evaluate"] and method == "POST":
            ch = e.evaluate_universe(reason="API 强制评估")
            return 200, {"ok": True, "消息": "已完成品种池评估", "结果": ch}

        # ----- 账户 -----
        if p == ["accounts"] and method == "GET":
            accts = [a.public_view() | {"运行中": a.name in e.runners} for a in self.cfg.accounts(include_disabled=True)]
            return 200, {"ok": True, "账户": accts}
        if p == ["accounts"] and method == "POST":
            if not body.get("name"):
                raise ApiError(400, "缺少账户名 name")
            try:
                self.cfg.upsert_account(body)
            except ValueError as ex:
                raise ApiError(400, f"账户配置校验失败: {ex}") from None
            return 200, {"ok": True, "消息": f"账户 {body['name']} 已保存，引擎将热加载生效"}
        if n == 2 and p[0] == "accounts" and method == "DELETE":
            if not self.cfg.delete_account(p[1]):
                raise ApiError(404, f"账户 {p[1]} 不存在")
            return 200, {"ok": True, "消息": f"账户 {p[1]} 已删除（不会自动平仓，交易所侧止损单保留）"}
        if n == 3 and p[0] == "accounts" and method == "POST":
            name, act = p[1], p[2]
            if self.cfg.get_account(name) is None:
                raise ApiError(404, f"账户 {name} 不存在")
            if act in ("enable", "disable"):
                self.cfg.set_account_enabled(name, act == "enable")
                return 200, {"ok": True, "消息": f"账户 {name} 已{'启用' if act == 'enable' else '停用'}，热加载后生效"}
            r = e.runners.get(name)
            if r is None:
                raise ApiError(409, f"账户 {name} 当前未运行")
            if act == "pause":
                r.pause("API 暂停")
                return 200, {"ok": True, "消息": f"账户 {name} 已暂停开新仓"}
            if act == "resume":
                r.resume()
                return 200, {"ok": True, "消息": f"账户 {name} 已恢复"}
            if act == "close_all":
                return 200, {"ok": True, "消息": f"账户 {name} 全部平仓已执行", "结果": r.close_all("API 全部平仓")}
            raise ApiError(404, f"未知操作 {act}")

        # ----- 策略 -----
        if p == ["strategies"] and method == "GET":
            return 200, {"ok": True, "策略": self.cfg.strategies}
        if n == 2 and p[0] == "strategies" and method == "POST":
            try:
                self.cfg.upsert_strategy(p[1], body)
            except ValueError as ex:
                raise ApiError(400, f"策略配置校验失败: {ex}") from None
            return 200, {"ok": True, "消息": f"策略 {p[1]} 已保存，引擎将热加载生效"}
        if n == 2 and p[0] == "strategies" and method == "DELETE":
            users = [a.name for a in self.cfg.accounts(include_disabled=True) if p[1] in a.strategies]
            if not self.cfg.delete_strategy(p[1]):
                raise ApiError(404, f"策略 {p[1]} 不存在")
            msg = f"策略 {p[1]} 已删除"
            if users:
                msg += f"（注意：账户 {users} 仍引用该策略，将被忽略）"
            return 200, {"ok": True, "消息": msg}

        # ----- 设置 -----
        if p == ["settings"] and method == "PATCH":
            if not body:
                raise ApiError(400, "请求体为空")
            try:
                self.cfg.update_settings(body)
            except (ValueError, TypeError) as ex:
                raise ApiError(400, f"设置更新失败: {ex}") from None
            return 200, {"ok": True, "消息": "设置已保存，引擎将热加载生效"}

        # ----- 仓位 / 交易 -----
        if p == ["positions"] and method == "GET":
            return 200, {"ok": True, "仓位": e.positions(q.get("account"))}
        if p == ["trade"] and method == "POST":
            acct = body.pop("account", None)
            if not acct:
                raise ApiError(400, "缺少 account")
            res = e.manual_trade(acct, **body)
            return (200 if res.get("ok") else 400), res
        if p == ["close"] and method == "POST":
            res = e.manual_close(body.get("account"), body.get("coin"), bool(body.get("all")))
            return (200 if res.get("ok") else 400), res
        if p == ["kill"] and method == "POST":
            e.kill(close=bool(body.get("close")), reason="API")
            return 200, {"ok": True, "消息": "KILL 已触发：所有账户停止开新仓" + ("并全部平仓" if body.get("close") else "")}
        if p == ["unkill"] and method == "POST":
            e.unkill()
            return 200, {"ok": True, "消息": "KILL 已解除"}
        if p == ["reload"] and method == "POST":
            try:
                self.cfg.reload()
            except Exception as ex:  # noqa: BLE001
                raise ApiError(400, f"配置重载失败，保留旧配置: {ex}") from None
            e.request_apply()
            return 200, {"ok": True, "消息": "配置已重新加载"}
        raise ApiError(404, f"接口不存在: {method} /{'/'.join(p)}")
