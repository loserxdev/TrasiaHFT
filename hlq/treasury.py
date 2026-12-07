"""资金管理：查询各 DEX / 现货余额，以及 HIP-3 DEX 保证金划转。

背景
- API 钱包（Agent）本身不持有资金，只替主钱包/子账户签名；交易用的是主钱包（或子账户）里的资金。
- HIP-3 美股永续（xyz 等 DEX）的保证金与主 DEX 分开。两种方式让 xyz 有保证金：
  1) 开启统一账户（userSetAbstraction / agentSetAbstraction = unifiedAccount）：下单时自动调用保证金，无需划转（推荐）；
  2) agentSendAsset：API 钱包在"同一账户"的 主DEX("") / 现货("spot") / xyz 之间划转 USDC
     （官方文档：destination 必须等于源地址，即只能转给自己）。
- 主钱包 → 子账户 的划转（subAccountTransfer）需要主钱包签名，这里不做。

agentSendAsset 签名方式：按 L1 action 由 API 钱包签名（与下单相同的签名方案）。
⚠️ 该签名格式 SDK 未内置，首次使用请先用 `make fund ... ARGS='--usd 1'` 小额验证。
"""
from __future__ import annotations

import logging
import time

from .config import AccountConfig
from .market import InfoClient

log = logging.getLogger("hlq.treasury")

USDC_TOKEN_FALLBACK = "USDC:0x6d1e7cde53ba9467b783cb7c530ce054"


def balances(info: InfoClient, user: str, dexs: list[str]) -> dict:
    """返回 {"spot_usdc", "perp": {dex: {"value","withdrawable","positions"}}, "abstraction"}。只读。"""
    out = {"perp": {}, "spot_usdc": 0.0, "abstraction": None}
    for dex in [""] + [d for d in dexs if d]:
        try:
            st = info.post({"type": "clearinghouseState", "user": user, "dex": dex})
        except Exception as e:  # noqa: BLE001
            log.warning("查询 DEX %s 余额失败: %s", dex or "主DEX", e)
            continue
        ms = st.get("marginSummary") or {}
        out["perp"][dex or ""] = {
            "value": float(ms.get("accountValue") or 0),
            "withdrawable": float(st.get("withdrawable") or 0),
            "positions": len(st.get("assetPositions") or []),
        }
    try:
        sp = info.post({"type": "spotClearinghouseState", "user": user})
        out["spot_usdc"] = next((float(b["total"]) for b in sp.get("balances", []) if b.get("coin") == "USDC"), 0.0)
    except Exception as e:  # noqa: BLE001
        log.warning("查询现货余额失败: %s", e)
    try:
        out["abstraction"] = info.post({"type": "userAbstraction", "user": user})
    except Exception:  # noqa: BLE001
        pass
    return out


def usdc_token(info: InfoClient) -> str:
    try:
        meta = info.post({"type": "spotMeta"})
        t = next(t for t in meta["tokens"] if t["name"] == "USDC")
        return f"USDC:{t['tokenId']}"
    except Exception:  # noqa: BLE001
        return USDC_TOKEN_FALLBACK


def agent_send_asset(acct: AccountConfig, source_dex: str, destination_dex: str, amount: float,
                     info: InfoClient | None = None) -> dict:
    """API 钱包在同一账户内划转 USDC（source/destination: "" 主DEX、"spot" 现货、"xyz" 等）。"""
    from eth_account import Account
    from hyperliquid.utils.constants import MAINNET_API_URL
    from hyperliquid.utils.signing import sign_l1_action

    if amount <= 0:
        raise ValueError("划转金额必须大于 0")
    info = info or InfoClient(acct.api_url)
    wallet = Account.from_key(acct.load_secret())
    user = acct.query_address
    nonce = int(time.time() * 1000)
    action = {
        "type": "agentSendAsset",
        "destination": user,
        "sourceDex": source_dex,
        "destinationDex": destination_dex,
        "token": usdc_token(info),
        "amount": f"{amount:.6f}".rstrip("0").rstrip("."),
        "fromSubAccount": acct.vault_address.lower() if acct.vault_address else "",
        "nonce": nonce,
    }
    is_mainnet = acct.api_url.rstrip("/") == MAINNET_API_URL
    sig = sign_l1_action(wallet, action, None, nonce, None, is_mainnet)
    import requests
    r = requests.post(acct.api_url.rstrip("/") + "/exchange",
                      json={"action": action, "nonce": nonce, "signature": sig, "vaultAddress": None}, timeout=15)
    try:
        res = r.json()
    except ValueError:
        res = {"status": "err", "response": r.text}
    ok = isinstance(res, dict) and res.get("status") == "ok"
    log.info("[%s] 划转 %s USDC：%s → %s，结果：%s", acct.name, action["amount"], source_dex or "主DEX",
             destination_dex or "主DEX", "成功" if ok else f"失败 {res}")
    return {"ok": ok, "response": res}


def ensure_dex_collateral(acct: AccountConfig, dex: str, min_usd: float, info: InfoClient | None = None,
                          source: str = "") -> dict:
    """确保 dex 上可用保证金 ≥ min_usd；统一账户模式下无需划转。返回执行情况。"""
    info = info or InfoClient(acct.api_url)
    b = balances(info, acct.query_address, [dex])
    if b.get("abstraction") in ("unifiedAccount", "portfolioMargin", "dexAbstraction"):
        return {"ok": True, "action": "无需划转", "reason": f"账户模式 {b['abstraction']} 会自动调用保证金"}
    have = (b["perp"].get(dex) or {}).get("withdrawable", 0.0)
    if have >= min_usd:
        return {"ok": True, "action": "无需划转", "reason": f"{dex} 可用 {have:.2f} ≥ {min_usd:.2f}"}
    need = round(min_usd - have, 2)
    src_avail = b["spot_usdc"] if source == "spot" else (b["perp"].get("") or {}).get("withdrawable", 0.0)
    if src_avail < need:
        return {"ok": False, "action": "资金不足", "reason": f"来源可用 {src_avail:.2f} < 需要 {need:.2f}"}
    r = agent_send_asset(acct, source, dex, need, info)
    return {"ok": r["ok"], "action": f"划转 {need:.2f} USDC → {dex}", "response": r["response"]}
