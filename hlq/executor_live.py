"""实盘执行器：通过 hyperliquid-python-sdk 签名下单（支持 HIP-3 dex、子账户/Vault、API 钱包）。

关键设计：
- 幂等：每笔订单带 Cloid；超时/连接中断/5xx 时不盲目重发，而是按 cloid 轮询 orderStatus，
  直到 expiresAfter 过期（之后交易所必然拒绝该动作）仍查不到才判定"确认未执行"。
  开仓单确认未执行后直接放弃（行情已变，不追单）；止损/平仓单确认未执行后才重试。
- 每个动作都设置 expiresAfter = now + expires_ms，防止网络延迟导致陈旧订单在很久之后被执行。
- 错误分类：网络/5xx/429/限流 → 抛 ExecutorUnavailable；业务拒单 → OrderResult(ok=False, error=中文+原文)。

TP/SL grouping 选择 —— "positionTpsl"（入场成交后用实际成交量单独挂）：
- 不用 normalTpsl（随父单一起提交）：官方文档明确"父单部分成交后被撤销时，子 TP/SL 会被全部撤销"，
  而 IOC 市价单剩余部分必然被撤销 → 部分成交时会出现"有仓无止损"，违反核心约定。
- positionTpsl 绑定在仓位上：仓位被平掉（任一触发、手动平仓、强平）后交易所会自动撤掉其余 TP/SL，
  不会留下孤儿 reduceOnly 触发单误伤之后同品种的新仓。我们按实际成交量挂单（固定数量，文档：指定数量的
  仓位 TP/SL 不随仓位变化）。
- SL 与 TP 分两次提交：SL 是关键单，单独提交可避免 TP 触发价无效导致整批（含 SL）被预校验拒绝。
- 兜底：最后一次重试改用 grouping="na"（普通 reduceOnly 触发单），以防 positionTpsl 因任何原因被拒。

schedule_cancel（dead man's switch）结论：文档写明到点后"all open orders will be canceled"，
而 TP/SL 触发单属于 open orders（frontendOpenOrders 中列出，orderStatus 有 scheduledCancel 状态），
因此它会连同止损单一起撤掉——进程挂掉时恰恰最需要止损。本项目依赖交易所原生 SL，故默认不启用；
仅提供 schedule_cancel() 方法，且在存在持仓时拒绝设置。
"""
from __future__ import annotations

import logging
import secrets
import threading
import time

import requests

from .executor_base import BaseExecutor, ExecutorUnavailable
from .market import MarketData
from .rounding import round_px, round_sz
from .state import is_sl_order, is_tp_order
from .types import ExchangePosition, OrderResult

log = logging.getLogger("hlq.live")

MIN_NOTIONAL_USD = 10.0
MAINNET_URL = "https://api.hyperliquid.xyz"
TESTNET_URL = "https://api.hyperliquid-testnet.xyz"
STABLE_TOKENS = ("USDC",)

# (英文关键字小写, 中文说明)
ERROR_MAP: list[tuple[str, str]] = [
    ("minimum value of", "订单名义价值低于最小要求（$10）"),
    ("insufficient margin", "保证金不足"),
    ("reduce only order would increase", "只减仓单会增加仓位（仓位可能已被平掉）"),
    ("could not immediately match", "IOC 订单未能立即成交（流动性不足或保护价过紧）"),
    ("invalid tp/sl price", "止盈/止损触发价无效（可能已越过当前价）"),
    ("no liquidity available", "市价单无可用流动性"),
    ("open interest is capped", "该品种未平仓量已达上限（OI cap），禁止加仓"),
    ("more aggressive than oracle", "OI 上限时价格比预言机更激进，被拒"),
    ("open interest too quickly", "未平仓量增长过快，被拒"),
    ("too far from oracle", "订单价格偏离预言机过远"),
    ("too far from reference", "订单价格偏离参考价过远（滑点过大）"),
    ("margin tier", "超过当前杠杆下的仓位档位上限"),
    ("tick size", "价格不符合最小变动单位"),
    ("does not exist", "账户或 API 钱包不存在（未入金 / 未授权 API 钱包 / 地址填错）"),
    ("post only", "只做 maker 单会立即成交"),
    ("insufficient spot balance", "现货余额不足"),
    ("leverage", "杠杆设置被拒"),
    ("isolated", "逐仓/全仓模式冲突"),
    ("expired", "请求已过期（网络延迟超过 expiresAfter）"),
    ("vault", "Vault/子账户相关错误"),
    ("signature", "签名无效"),
    ("nonce", "nonce 无效"),
]
UNAVAILABLE_KEYS = ("rate limit", "too many", "429", "temporarily", "try again", "overloaded",
                    "internal server", "bad gateway", "service unavailable", "gateway timeout")

ORDER_STATUS_CN = {
    "canceled": "已撤销", "rejected": "下单被拒", "marginCanceled": "保证金不足被撤",
    "openInterestCapCanceled": "OI 上限被撤", "selfTradeCanceled": "自成交被撤", "reduceOnlyCanceled": "只减仓被撤",
    "siblingFilledCanceled": "兄弟 TP/SL 已成交被撤", "liquidatedCanceled": "强平被撤",
    "scheduledCancel": "定时撤单", "tickRejected": "价格精度不合法", "minTradeNtlRejected": "名义价值不足 $10",
    "perpMarginRejected": "保证金不足", "reduceOnlyRejected": "只减仓被拒", "iocCancelRejected": "IOC 未成交",
    "badTriggerPxRejected": "触发价无效", "marketOrderNoLiquidityRejected": "无流动性",
    "positionIncreaseAtOpenInterestCapRejected": "OI 上限", "positionFlipAtOpenInterestCapRejected": "OI 上限",
    "tooAggressiveAtOpenInterestCapRejected": "OI 上限价格过激", "openInterestIncreaseRejected": "OI 增长过快",
    "oracleRejected": "价格偏离预言机过远", "perpMaxPositionRejected": "超过仓位档位上限",
}


def translate_error(msg) -> str:
    """把交易所英文错误翻译为"中文说明（原文: ...）"。"""
    s = str(msg)
    low = s.lower()
    for key, cn in ERROR_MAP:
        if key in low:
            return f"{cn}（原文: {s}）"
    if s in ORDER_STATUS_CN:
        return f"{ORDER_STATUS_CN[s]}（状态: {s}）"
    return f"交易所拒绝（原文: {s}）"


def is_unavailable_msg(msg) -> bool:
    low = str(msg).lower()
    return any(k in low for k in UNAVAILABLE_KEYS)


class _Ambiguous(Exception):
    """请求结果未知（超时/连接中断/5xx）：订单可能已被执行，必须按 cloid 查询确认。"""


class _Rejected(Exception):
    """业务拒绝（确定未执行）。"""

    def __init__(self, msg: str, raw=None):
        super().__init__(msg)
        self.msg = msg
        self.raw = raw


def _sdk_errors():
    from hyperliquid.utils.error import ClientError, ServerError
    return ClientError, ServerError


class LiveExecutor(BaseExecutor):
    def __init__(self, acct, market: MarketData, costs: dict, perp_dexs: list[str], *,
                 exchange=None, expires_ms: int = 10_000, timeout: float = 10.0, sl_retries: int = 2,
                 resolve_grace_ms: int = 2_000, resolve_hard_ms: int = 30_000, poll_interval: float = 0.5):
        self.acct = acct
        self.name = acct.name
        self.dry_run = False
        self.market = market
        self.costs = dict(costs or {})
        dexs = [""]
        for d in perp_dexs or []:
            if d and d not in dexs:
                dexs.append(d)
        self.perp_dexs = dexs
        self.address = acct.query_address
        self.expires_ms = int(expires_ms)
        self.timeout = timeout
        self.sl_retries = int(sl_retries)
        self.resolve_grace_ms = resolve_grace_ms
        self.resolve_hard_ms = resolve_hard_ms
        self.poll_interval = poll_interval
        self.lock = threading.RLock()
        self._ex = exchange
        self._lev_cache: dict[str, tuple[int, bool]] = {}
        self._abstraction: tuple[float, str] | None = None
        self._sleep = time.sleep
        self._time = time.time

    # ------------------------------------------------------------------
    # SDK 初始化
    # ------------------------------------------------------------------
    @property
    def base_url(self) -> str:
        if self.acct.api_url:
            return self.acct.api_url.rstrip("/")
        return TESTNET_URL if self.acct.network == "testnet" else MAINNET_URL

    def _exchange(self):
        if self._ex is not None:
            return self._ex
        with self.lock:
            if self._ex is not None:
                return self._ex
            from eth_account import Account
            from hyperliquid.exchange import Exchange
            ClientError, ServerError = _sdk_errors()
            wallet = Account.from_key(self.acct.load_secret())
            try:
                # SDK 遇到不存在的 dex 会 KeyError，先过滤
                r = requests.post(self.base_url + "/info", json={"type": "perpDexs"}, timeout=self.timeout)
                r.raise_for_status()
                names = {d["name"] for d in r.json() if d}
                dexs = [d for d in self.perp_dexs if d == "" or d in names]
                missing = [d for d in self.perp_dexs if d not in dexs]
                if missing:
                    log.warning("账户 %s: dex %s 在 %s 上不存在，已忽略", self.name, missing, self.base_url)
                self.perp_dexs = dexs
                acct_addr = self.acct.account_address if str(self.acct.account_address).startswith("0x") else None
                self._ex = Exchange(wallet, self.base_url, account_address=acct_addr,
                                    vault_address=self.acct.vault_address or None,
                                    perp_dexs=dexs, timeout=self.timeout)
            except (requests.RequestException, ServerError, ClientError) as e:
                raise ExecutorUnavailable(f"账户 {self.name}: 初始化交易所连接失败：{e!r}") from e
            if wallet.address.lower() != str(self.acct.account_address).lower():
                log.info("账户 %s: 使用 API 钱包 %s 代 %s 签名", self.name, wallet.address, self.address)
            return self._ex

    @property
    def info(self):
        return self._exchange().info

    def _now_ms(self) -> int:
        return int(self._time() * 1000)

    @staticmethod
    def _new_cloid():
        from hyperliquid.utils.types import Cloid
        return Cloid("0x" + secrets.token_hex(16))

    def _info_call(self, fn, *args, what: str = "查询"):
        """Info 读请求：任何网络/服务端/限流错误 → ExecutorUnavailable。"""
        ClientError, ServerError = _sdk_errors()
        try:
            return fn(*args)
        except ExecutorUnavailable:
            raise
        except (requests.RequestException, ServerError, ClientError) as e:
            raise ExecutorUnavailable(f"账户 {self.name}: {what}失败（网络/交易所不可用）：{e!r}") from e

    # ------------------------------------------------------------------
    # 元数据 / 价格
    # ------------------------------------------------------------------
    @staticmethod
    def _dex_of(coin: str) -> str:
        return coin.split(":", 1)[0] if ":" in coin else ""

    def _asset_meta(self, coin: str) -> tuple[int, int, bool]:
        """(sz_decimals, max_leverage, only_isolated)。优先 MarketData，缺失时用 SDK 元数据。"""
        try:
            a = self.market.asset(coin)
            return a.sz_decimals, int(a.max_leverage or 1), bool(a.only_isolated)
        except Exception:  # noqa: BLE001
            info = self.info
            if coin not in info.name_to_coin:
                raise _Rejected(f"未知品种 {coin}（不在已加载的 dex {self.perp_dexs} 中）")
            szd = info.asset_to_sz_decimals[info.name_to_asset(coin)]
            return szd, 50, False

    def _price(self, coin: str) -> float:
        try:
            p = float(self.market.price(coin))
            if p > 0:
                return p
        except Exception:  # noqa: BLE001
            pass
        mids = self._info_call(self.info.all_mids, self._dex_of(coin), what="获取中间价")
        if coin not in mids:
            raise _Rejected(f"{coin} 没有可用价格")
        return float(mids[coin])

    # ------------------------------------------------------------------
    # 读取：权益 / 仓位 / 挂单
    # ------------------------------------------------------------------
    def _abstraction_mode(self) -> str:
        now = self._time()
        if self._abstraction and now - self._abstraction[0] < 600:
            return self._abstraction[1]
        try:
            mode = str(self.info.query_user_abstraction_state(self.address) or "default")
        except Exception as e:  # noqa: BLE001
            log.debug("查询 userAbstraction 失败：%s", e)
            mode = self._abstraction[1] if self._abstraction else "default"
        self._abstraction = (now, mode)
        return mode

    def _user_states(self) -> dict[str, dict]:
        return {d: self._info_call(self.info.user_state, self.address, d, what=f"读取 {d or '主'} dex 账户状态")
                for d in self.perp_dexs}

    def equity(self) -> float:
        """账户权益（USD）。

        - 默认 / dexAbstraction：每个 dex 的抵押分开记账（dex abstraction 只是自动划转），
          权益 = Σ 各 dex clearinghouseState.marginSummary.accountValue，不会重复计算。
        - unifiedAccount / portfolioMargin：官方说明此时应以现货余额为交易账户余额，
          权益 = 现货 USDC total + Σ 各 dex 未实现盈亏（假设现货余额不含永续浮盈，见报告）。
        """
        states = self._user_states()
        mode = self._abstraction_mode()
        if mode in ("unifiedAccount", "portfolioMargin"):
            spot = self._info_call(self.info.spot_user_state, self.address, what="读取现货余额")
            usdc = sum(float(b.get("total") or 0) for b in spot.get("balances", []) if b.get("coin") in STABLE_TOKENS)
            upnl = sum(float(ap["position"].get("unrealizedPnl") or 0)
                       for st in states.values() for ap in st.get("assetPositions", []))
            return usdc + upnl
        return sum(float((st.get("marginSummary") or {}).get("accountValue") or 0) for st in states.values())

    @staticmethod
    def _parse_positions(state: dict) -> dict[str, ExchangePosition]:
        out = {}
        for ap in state.get("assetPositions", []) or []:
            p = ap.get("position") or {}
            szi = float(p.get("szi") or 0)
            if szi == 0:
                continue
            lev = (p.get("leverage") or {}).get("value")
            liq = p.get("liquidationPx")
            out[p["coin"]] = ExchangePosition(
                coin=p["coin"], szi=szi, entry_px=float(p.get("entryPx") or 0),
                unrealized_pnl=float(p.get("unrealizedPnl") or 0),
                liquidation_px=float(liq) if liq not in (None, "") else None,
                leverage=int(lev) if lev is not None else None, margin_used=float(p.get("marginUsed") or 0),
            )
        return out

    def positions(self) -> dict[str, ExchangePosition]:
        out: dict[str, ExchangePosition] = {}
        for st in self._user_states().values():
            out.update(self._parse_positions(st))
        return out

    def _position(self, coin: str) -> ExchangePosition | None:
        dex = self._dex_of(coin)
        st = self._info_call(self.info.user_state, self.address, dex, what="读取仓位")
        return self._parse_positions(st).get(coin)

    def open_orders(self) -> list[dict]:
        out = []
        for d in self.perp_dexs:
            rows = self._info_call(self.info.frontend_open_orders, self.address, d, what="读取挂单") or []
            for o in rows:
                coin = o.get("coin", "")
                if coin.startswith("@") or "/" in coin:   # 主 dex 会附带现货挂单，忽略
                    continue
                out.append({
                    "coin": coin, "oid": o.get("oid"), "side": o.get("side"), "is_buy": o.get("side") == "B",
                    "sz": float(o.get("sz") or 0), "origSz": float(o.get("origSz") or 0),
                    "isTrigger": bool(o.get("isTrigger")), "triggerPx": float(o.get("triggerPx") or 0),
                    "orderType": o.get("orderType"), "reduceOnly": bool(o.get("reduceOnly")),
                    "isPositionTpsl": bool(o.get("isPositionTpsl")), "limitPx": float(o.get("limitPx") or 0),
                    "triggerCondition": o.get("triggerCondition"), "cloid": o.get("cloid"),
                    "timestamp": o.get("timestamp"),
                })
        return out

    # ------------------------------------------------------------------
    # 下单核心：签名发送 + 结果解析 + 按 cloid 确认
    # ------------------------------------------------------------------
    def _parse_action_resp(self, resp, n: int):
        """解析 /exchange 响应。返回 response.data（订单类为 statuses 列表）。"""
        if not isinstance(resp, dict):
            raise _Ambiguous(f"无法解析交易所响应：{resp!r}")
        if "error" in resp and "status" not in resp:          # SDK：响应不是 JSON
            raise _Ambiguous(f"交易所响应异常：{resp['error']}")
        if resp.get("status") == "err":
            msg = resp.get("response")
            if is_unavailable_msg(msg):
                raise ExecutorUnavailable(f"账户 {self.name}: 交易所限流/繁忙：{msg}")
            raise _Rejected(translate_error(msg), resp)
        data = (resp.get("response") or {}).get("data")
        if n and isinstance(data, dict) and "statuses" in data:
            sts = list(data["statuses"])
            if len(sts) == 1 and n > 1:                    # 预校验失败时只返回一个错误
                sts = sts * n
            return sts
        return data

    def _signed_call(self, fn, *args, n: int = 0, expires_at: int | None = None, **kw):
        """发送签名动作（设置 expiresAfter）。超时/连接中断/5xx → _Ambiguous；429 → ExecutorUnavailable；
        其它 4xx/业务错误 → _Rejected。"""
        ClientError, ServerError = _sdk_errors()
        ex = self._exchange()
        with self.lock:
            ex.set_expires_after(expires_at or (self._now_ms() + self.expires_ms))
            try:
                resp = fn(*args, **kw)
            except (requests.Timeout, requests.ConnectionError) as e:
                raise _Ambiguous(f"网络超时/连接中断：{e!r}") from e
            except ServerError as e:
                raise _Ambiguous(f"交易所服务器错误 {getattr(e, 'status_code', '')}：{getattr(e, 'message', e)}") from e
            except ClientError as e:
                if getattr(e, "status_code", None) == 429:
                    raise ExecutorUnavailable(f"账户 {self.name}: 请求过于频繁（HTTP 429），交易所限流") from e
                raise _Rejected(f"请求被拒绝（HTTP {e.status_code}）：{translate_error(e.error_message)}", e) from e
            except requests.RequestException as e:
                raise _Ambiguous(f"网络错误：{e!r}") from e
            except (KeyError, ValueError, TypeError) as e:
                raise _Rejected(f"请求构造失败：{e!r}", e) from e
            finally:
                ex.set_expires_after(None)
        return self._parse_action_resp(resp, n)

    def _status_from_order(self, od: dict) -> dict:
        """把 orderStatus 结果转换成与下单响应相同形状的 status。"""
        order = od.get("order") or {}
        st = od.get("status")
        oid = order.get("oid")
        orig = float(order.get("origSz") or 0)
        rem = float(order.get("sz") or 0)
        filled = max(orig - rem, 0.0)
        if st == "open":
            if filled > 0 and not order.get("isTrigger"):
                return {"filled": {"totalSz": filled, "avgPx": self._avg_fill_px(oid) or order.get("limitPx"),
                                   "oid": oid}, "_still_open": True}
            return {"resting": {"oid": oid}}
        if st == "triggered":
            return {"resting": {"oid": oid}, "_triggered": True}
        if filled > 0 and not order.get("isTrigger"):
            return {"filled": {"totalSz": filled, "avgPx": self._avg_fill_px(oid) or order.get("limitPx"), "oid": oid}}
        if st == "filled":
            return {"filled": {"totalSz": orig, "avgPx": self._avg_fill_px(oid) or order.get("limitPx"), "oid": oid}}
        return {"error": st or "unknown"}

    def _avg_fill_px(self, oid) -> float | None:
        try:
            fills = self.info.user_fills_by_time(self.address, self._now_ms() - 10 * 60_000)
        except Exception:  # noqa: BLE001
            return None
        mine = [f for f in fills or [] if f.get("oid") == oid]
        sz = sum(float(f["sz"]) for f in mine)
        if sz <= 0:
            return None
        return sum(float(f["sz"]) * float(f["px"]) for f in mine) / sz

    def _resolve_cloid(self, cloid, expires_at: int) -> dict | None:
        """请求结果未知时按 cloid 轮询订单状态。

        返回 status dict（订单已到达交易所）；返回 None = 已过 expiresAfter 仍查不到 → 确认未执行；
        长时间无法查询 → 抛 ExecutorUnavailable（结果未知，需对账）。
        """
        confirm_after = expires_at + self.resolve_grace_ms
        hard = confirm_after + self.resolve_hard_ms
        while True:
            r = None
            try:
                r = self.info.query_order_by_cloid(self.address, cloid)
            except Exception as e:  # noqa: BLE001
                log.warning("按 cloid %s 查询订单失败：%r", cloid.to_raw(), e)
            if isinstance(r, dict) and r.get("status") == "order":
                st = self._status_from_order(r.get("order") or {})
                log.info("cloid %s 已在交易所：%s", cloid.to_raw(), st)
                return st
            now = self._now_ms()
            if r is not None and now > confirm_after:
                log.info("cloid %s 在 expiresAfter 之后仍不存在，确认未执行", cloid.to_raw())
                return None
            if now > hard:
                raise ExecutorUnavailable(f"账户 {self.name}: 下单结果未知（cloid {cloid.to_raw()}），"
                                          f"无法查询订单状态，请等待对账")
            self._sleep(self.poll_interval)

    def _place_one(self, req: dict, grouping="na") -> dict | None:
        """幂等下单一张：返回 status（filled/resting/error/字符串）或 None（超时后确认未执行）。"""
        if req.get("cloid") is None:
            req["cloid"] = self._new_cloid()
        expires_at = self._now_ms() + self.expires_ms
        try:
            sts = self._signed_call(self._exchange().bulk_orders, [req], n=1, expires_at=expires_at,
                                    grouping=grouping)
            return sts[0] if sts else {"error": "空响应"}
        except _Ambiguous as e:
            log.warning("账户 %s 下单结果未知（%s），按 cloid %s 确认，不盲目重发", self.name, e, req["cloid"].to_raw())
            return self._resolve_cloid(req["cloid"], expires_at)

    def _oid_by_cloid(self, cloid) -> int | None:
        try:
            r = self.info.query_order_by_cloid(self.address, cloid)
            if isinstance(r, dict) and r.get("status") == "order":
                return (r["order"].get("order") or {}).get("oid")
        except Exception:  # noqa: BLE001
            pass
        return None

    trigger_confirm_s = 6.0

    def _confirm_trigger_oid(self, coin: str, cloid) -> int | None:
        """轮询确认触发单订单号：先按 cloid 查 orderStatus，再在挂单列表中按 cloid 匹配。"""
        raw = cloid.to_raw() if hasattr(cloid, "to_raw") else str(cloid)
        deadline = self._now_ms() + self.trigger_confirm_s * 1000
        while True:
            oid = self._oid_by_cloid(cloid)
            if oid:
                return oid
            try:
                for o in self.open_orders():
                    if o.get("coin") == coin and str(o.get("cloid") or "").lower() == raw.lower():
                        return o.get("oid")
            except Exception:  # noqa: BLE001
                pass
            if self._now_ms() >= deadline:
                return None
            self._sleep(0.5)

    @staticmethod
    def _fill_of(st) -> tuple[float, float, int | None]:
        if isinstance(st, dict) and "filled" in st:
            f = st["filled"]
            return float(f.get("totalSz") or 0), float(f.get("avgPx") or 0), f.get("oid")
        return 0.0, 0.0, None

    def _cancel_oids(self, coin: str, oids: list[int]) -> list[str]:
        """撤单；返回错误列表（"已不存在"类错误视为成功）。"""
        errs = []
        for i in range(0, len(oids), 20):
            chunk = oids[i:i + 20]
            try:
                sts = self._signed_call(self._exchange().bulk_cancel,
                                        [{"coin": coin, "oid": int(o)} for o in chunk], n=len(chunk))
            except _Ambiguous as e:
                errs.append(f"撤单结果未知：{e}")
                continue
            except _Rejected as e:
                errs.append(e.msg)
                continue
            for o, st in zip(chunk, sts or []):
                if isinstance(st, dict) and "error" in st:
                    if "never placed" in str(st["error"]) or "already canceled" in str(st["error"]):
                        continue
                    errs.append(f"oid {o}: {translate_error(st['error'])}")
        return errs

    def _set_leverage(self, coin: str, lev: int, is_cross: bool) -> str | None:
        if self._lev_cache.get(coin) == (lev, is_cross):
            return None
        try:
            self._signed_call(self._exchange().update_leverage, lev, coin, is_cross)
        except _Ambiguous as e:
            raise ExecutorUnavailable(f"账户 {self.name}: 设置杠杆时网络异常：{e}") from e
        except _Rejected as e:
            self._lev_cache.pop(coin, None)
            return f"设置杠杆 {lev}x（{'全仓' if is_cross else '逐仓'}）失败：{e.msg}"
        self._lev_cache[coin] = (lev, is_cross)
        log.info("账户 %s: %s 杠杆设为 %dx %s", self.name, coin, lev, "全仓" if is_cross else "逐仓")
        return None

    # ------------------------------------------------------------------
    # 触发单（SL/TP）
    # ------------------------------------------------------------------
    def _place_trigger(self, coin: str, pos_is_long: bool, sz: float, trigger_px: float, tpsl: str,
                       retries: int) -> tuple[int | None, str | None]:
        """挂 reduceOnly 市价触发单，失败重试 retries 次。返回 (oid, error)。

        最后一次重试改用 grouping="na" 兜底（见模块说明）。limit_px 与 triggerPx 相同（与 SDK 示例一致；
        市价触发单成交时交易所使用 10% 滑点容忍，limit_px 不影响成交）。
        """
        szd, _, _ = self._asset_meta(coin)
        tpx = round_px(trigger_px, szd)
        sz = round_sz(sz, szd)
        err = None
        attempts = 1 + max(retries, 0)
        for i in range(attempts):
            grouping = "na" if (i == attempts - 1 and attempts > 1) else "positionTpsl"
            req = {"coin": coin, "is_buy": not pos_is_long, "sz": sz, "limit_px": tpx,
                   "order_type": {"trigger": {"triggerPx": tpx, "isMarket": True, "tpsl": tpsl}},
                   "reduce_only": True, "cloid": self._new_cloid()}
            try:
                st = self._place_one(req, grouping=grouping)
            except _Rejected as e:
                err = e.msg
            except ExecutorUnavailable as e:
                err = str(e)
            else:
                if st is None:
                    err = "请求超时且确认未执行"
                elif isinstance(st, dict) and "resting" in st:
                    return st["resting"].get("oid"), None
                elif isinstance(st, dict) and "filled" in st:
                    return st["filled"].get("oid"), None   # 立即触发并成交（仓位已被平）
                elif isinstance(st, dict) and "error" in st:
                    err = translate_error(st["error"])
                elif isinstance(st, str):                   # 如 "waitingForTrigger"：交易所已接受
                    # 主网实测：刚提交的触发单约 1 秒后才能被 orderStatus 查到，必须轮询，不能只查一次
                    oid = self._confirm_trigger_oid(coin, req["cloid"])
                    if oid:
                        return oid, None
                    # 已被交易所接受 → 不能重试（否则重复挂单）；交由调用方处理（开仓场景会平仓，触发单随仓位撤销）
                    return None, f"触发单已提交（{st}）但 {self.trigger_confirm_s:.0f} 秒内无法确认订单号"
                else:
                    err = f"未知响应 {st!r}"
            log.warning("账户 %s: %s %s 挂单失败（第 %d/%d 次）：%s", self.name, coin,
                        "止损" if tpsl == "sl" else "止盈", i + 1, attempts, err)
            if err and "只减仓单会增加仓位" in err:
                break
            if i < attempts - 1:
                self._sleep(0.5 * (i + 1))
        return None, err

    # ------------------------------------------------------------------
    # BaseExecutor 交易接口
    # ------------------------------------------------------------------
    def open_position(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None,
                      leverage: int) -> OrderResult:
        with self.lock:
            side_cn = "多" if is_long else "空"
            try:
                szd, max_lev, only_iso = self._asset_meta(coin)
                sz = round_sz(size, szd)
                px = self._price(coin)
            except _Rejected as e:
                return OrderResult(ok=False, error=e.msg)
            if sz <= 0 or sz * px < MIN_NOTIONAL_USD:
                return OrderResult(ok=False, error=f"{coin}: 订单名义价值 ${sz * px:.2f} 低于最小 $10")
            if sl is None or (is_long and sl >= px) or ((not is_long) and sl <= px):
                return OrderResult(ok=False, error=f"{coin}: 止损价 {sl} 无效（当前价 {px}），拒绝开仓")
            lev = max(1, min(int(leverage or 1), max_lev))
            err = self._set_leverage(coin, lev, is_cross=not only_iso)
            if err:
                return OrderResult(ok=False, error=f"{coin}: {err}")

            slip = float(self.costs.get("market_slippage", 0.01))
            limit = round_px(px * (1 + slip) if is_long else px * (1 - slip), szd)
            req = {"coin": coin, "is_buy": is_long, "sz": sz, "limit_px": limit,
                   "order_type": {"limit": {"tif": "Ioc"}}, "reduce_only": False}
            try:
                st = self._place_one(req)
            except _Rejected as e:
                return OrderResult(ok=False, error=f"{coin} 开{side_cn}被拒：{e.msg}", raw=e.raw)
            if st is None:
                return OrderResult(ok=False, error=f"{coin} 开{side_cn}请求超时，已确认未成交，放弃本次开仓（不重发）")
            if isinstance(st, dict) and "error" in st:
                return OrderResult(ok=False, error=f"{coin} 开{side_cn}被拒：{translate_error(st['error'])}", raw=st)
            filled, avg, oid = self._fill_of(st)
            if isinstance(st, dict) and ("resting" in st or st.get("_still_open")):
                rest_oid = (st.get("resting") or {}).get("oid") or oid
                if rest_oid:
                    self._cancel_oids(coin, [rest_oid])     # IOC 理论上不会挂单，保险起见撤掉
            if filled <= 0:
                return OrderResult(ok=False, error=f"{coin} 开{side_cn}未成交", raw=st)
            filled = round_sz(filled, szd)
            if filled + 1e-12 < sz:
                log.warning("账户 %s: %s 部分成交 %s/%s，按实际成交量挂保护单", self.name, coin, filled, sz)
            log.info("账户 %s: 开%s %s %s @ %s（oid %s）", self.name, side_cn, coin, filled, avg, oid)

            # —— 挂止损（关键）——
            try:
                now_px = self._price(coin)
            except Exception:  # noqa: BLE001
                now_px = avg or px
            if (is_long and sl >= now_px) or ((not is_long) and sl <= now_px):
                sl_oid, sl_err = None, f"成交后价格 {now_px} 已越过止损 {sl}"
            else:
                sl_oid, sl_err = self._place_trigger(coin, is_long, filled, sl, "sl", self.sl_retries)
            if not sl_oid:
                log.error("账户 %s: %s 止损挂单失败（%s），立即市价平仓！", self.name, coin, sl_err)
                try:
                    cr = self.close_position(coin, filled, reason="止损挂单失败")
                except ExecutorUnavailable as e:
                    log.critical("账户 %s: %s 止损挂单失败且无法平仓（交易所不可用），仓位无保护！", self.name, coin)
                    raise ExecutorUnavailable(f"{coin} 止损挂单失败且平仓时交易所不可用，仓位可能无保护：{e}") from e
                tail = f"已市价平仓（成交 {cr.filled_sz} @ {cr.avg_px}）" if cr.ok else f"平仓也失败：{cr.error}（需人工处理！）"
                return OrderResult(ok=False, filled_sz=filled, avg_px=avg, oid=oid,
                                   error=f"{coin} 止损挂单失败：{sl_err}；{tail}", raw={"entry": st, "close": cr.raw})

            # —— 挂止盈（非关键，失败只告警）——
            tp_oid, tp_err = None, None
            if tp is not None:
                if (is_long and tp > now_px) or ((not is_long) and tp < now_px):
                    tp_oid, tp_err = self._place_trigger(coin, is_long, filled, tp, "tp", 1)
                else:
                    tp_err = f"止盈价 {tp} 已越过当前价 {now_px}"
                if tp_err:
                    log.warning("账户 %s: %s 止盈未挂上：%s（仓位仍有止损保护）", self.name, coin, tp_err)
            return OrderResult(ok=True, filled_sz=filled, avg_px=avg, oid=oid, sl_oid=sl_oid, tp_oid=tp_oid,
                               raw={"entry": st, "requested_sz": sz, "partial": filled + 1e-12 < sz,
                                    "tp_error": tp_err})

    def close_position(self, coin: str, size: float | None = None, reason: str = "") -> OrderResult:
        """reduceOnly IOC 平仓；未成交则逐步加大滑点重试（极端行情）。完全平掉后撤销该品种剩余挂单；
        部分平仓时保留触发单（reduceOnly 固定数量触发单在剩余仓位上依然有效，避免裸仓）。"""
        with self.lock:
            pos = self._position(coin)
            if pos is None:
                self.cancel_all(coin)
                return OrderResult(ok=True, filled_sz=0.0, raw={"note": "无持仓"})
            try:
                szd, _, _ = self._asset_meta(coin)
            except _Rejected as e:
                return OrderResult(ok=False, error=e.msg)
            total = abs(pos.szi)
            target = total if size is None else min(round_sz(size, szd), total)
            is_buy = pos.szi < 0
            base = float(self.costs.get("market_slippage", 0.01))
            slips = [base, min(base * 3, 0.05), min(base * 6, 0.08)]
            filled, notional, last_oid, err = 0.0, 0.0, None, None
            for slip in slips:
                remaining = round_sz(target - filled, szd)
                if remaining <= 0:
                    break
                try:
                    px = self._price(coin)
                except _Rejected as e:
                    err = e.msg
                    break
                limit = round_px(px * (1 + slip) if is_buy else px * (1 - slip), szd)
                req = {"coin": coin, "is_buy": is_buy, "sz": remaining, "limit_px": limit,
                       "order_type": {"limit": {"tif": "Ioc"}}, "reduce_only": True}
                try:
                    st = self._place_one(req)
                except _Rejected as e:
                    err = e.msg
                    if "只减仓单会增加仓位" in err:
                        break
                    continue
                if st is None:
                    err = "平仓请求超时且确认未执行"
                    continue
                if isinstance(st, dict) and "error" in st:
                    err = translate_error(st["error"])
                    if "只减仓单会增加仓位" in err:
                        break
                    log.warning("账户 %s: %s 平仓未成交（滑点 %.1f%%）：%s，加大滑点重试", self.name, coin, slip * 100, err)
                    continue
                f, a, last_oid = self._fill_of(st)
                filled += f
                notional += f * a
            avg = notional / filled if filled > 0 else 0.0
            try:
                left = self._position(coin)
            except ExecutorUnavailable:
                left = pos if filled <= 0 else None
            fully_closed = left is None
            if fully_closed:
                try:
                    self.cancel_all(coin)
                except ExecutorUnavailable as e:
                    log.warning("账户 %s: %s 已平仓，但撤剩余触发单失败：%s", self.name, coin, e)
            done = fully_closed or filled + 1e-12 >= target
            log.info("账户 %s: 平仓 %s %s/%s @ %.6g（%s）%s", self.name, coin, filled, target, avg, reason,
                     "" if done else f"未完成：{err}")
            return OrderResult(ok=done, filled_sz=filled, avg_px=avg, oid=last_oid,
                               error=None if done else f"{coin} 平仓未完成（{filled}/{target}）：{err}",
                               raw={"reason": reason, "fully_closed": fully_closed})

    def replace_stop(self, coin: str, is_long: bool, size: float, new_sl: float,
                     old_oid: int | None) -> OrderResult:
        """先挂新 SL，成功后再撤旧 SL（任何时刻至少有一张止损）。"""
        with self.lock:
            try:
                oid, err = self._place_trigger(coin, is_long, size, new_sl, "sl", self.sl_retries)
            except _Rejected as e:
                oid, err = None, e.msg
            if not oid:
                return OrderResult(ok=False, error=f"{coin} 新止损 {new_sl} 挂单失败，旧止损保留：{err}")
            if old_oid is not None and int(old_oid) != int(oid):
                errs = self._cancel_oids(coin, [int(old_oid)])
                if errs:
                    log.warning("账户 %s: %s 撤旧止损 %s 失败：%s（同时存在两张止损，均为 reduceOnly）",
                                self.name, coin, old_oid, errs)
            return OrderResult(ok=True, sl_oid=oid)

    def ensure_protection(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None) -> OrderResult:
        """检查是否有覆盖仓位数量的止损单；没有/数量不足则补挂全量止损并撤掉旧的；有 tp 但无止盈单则补挂。"""
        with self.lock:
            orders = [o for o in self.open_orders() if o["coin"] == coin]
            try:
                cur = self._price(coin)
            except Exception:  # noqa: BLE001
                cur = None
            sls = [o for o in orders if is_sl_order(o, is_long, cur)]
            cover = sum(o["sz"] for o in sls)
            placed = []
            if cover + 1e-9 < size:
                if cur and ((is_long and sl >= cur) or ((not is_long) and sl <= cur)):
                    return OrderResult(ok=False, error=f"{coin} 止损价 {sl} 已越过当前价 {cur}，无法补挂")
                try:
                    oid, err = self._place_trigger(coin, is_long, size, sl, "sl", self.sl_retries)
                except _Rejected as e:
                    oid, err = None, e.msg
                if not oid:
                    return OrderResult(ok=False, error=f"{coin} 补挂止损失败：{err}")
                placed.append(f"SL {sl} × {size}")
                old = [o["oid"] for o in sls if o["oid"] != oid]
                if old:
                    self._cancel_oids(coin, old)
                sl_oid = oid
            else:
                sl_oid = max(sls, key=lambda o: o["sz"])["oid"]
            tps = [o for o in orders if is_tp_order(o, is_long)]
            tp_oid = tps[0]["oid"] if tps else None
            if tp is not None and not tps and (cur is None or (is_long and tp > cur) or ((not is_long) and tp < cur)):
                try:
                    tp_oid, tp_err = self._place_trigger(coin, is_long, size, tp, "tp", 1)
                except _Rejected as e:
                    tp_oid, tp_err = None, e.msg
                if tp_oid:
                    placed.append(f"TP {tp} × {size}")
                else:
                    log.warning("账户 %s: %s 补挂止盈失败：%s", self.name, coin, tp_err)
            return OrderResult(ok=True, sl_oid=sl_oid, tp_oid=tp_oid, raw={"placed": placed} if placed else None)

    def cancel_all(self, coin: str | None = None) -> None:
        with self.lock:
            orders = [o for o in self.open_orders() if coin is None or o["coin"] == coin]
            by_coin: dict[str, list[int]] = {}
            for o in orders:
                by_coin.setdefault(o["coin"], []).append(o["oid"])
            for c, oids in by_coin.items():
                errs = self._cancel_oids(c, oids)
                if errs:
                    log.warning("账户 %s: 撤销 %s 挂单部分失败：%s", self.name, c, errs)
                else:
                    log.info("账户 %s: 已撤销 %s 的 %d 张挂单", self.name, c, len(oids))

    def schedule_cancel(self, delay_s: float | None) -> bool:
        """dead man's switch：delay_s 秒后撤销全部挂单（None = 取消定时）。

        注意：会连同 TP/SL 触发单一起撤掉，因此存在持仓时拒绝设置（见模块说明），引擎默认不调用。
        """
        with self.lock:
            if delay_s is not None and self.positions():
                log.warning("账户 %s: 存在持仓，拒绝设置 scheduleCancel（会撤掉止损单）", self.name)
                return False
            t = None if delay_s is None else self._now_ms() + int(max(delay_s, 5) * 1000)
            try:
                self._signed_call(self._exchange().schedule_cancel, t)
            except (_Ambiguous, _Rejected) as e:
                log.warning("账户 %s: scheduleCancel 失败：%s", self.name, e)
                return False
            return True
