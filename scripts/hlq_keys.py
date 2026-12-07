"""私钥 / 账户一键配置工具（由 Makefile 调用）。

用法：
  python scripts/hlq_keys.py add [--account NAME]      交互式添加/更新账户并录入 API 钱包私钥
  python scripts/hlq_keys.py list                      列出账户与私钥配置状态（不显示私钥）
  python scripts/hlq_keys.py verify --account NAME     在线校验：API 钱包是否已被主钱包授权、账户权益
  python scripts/hlq_keys.py remove --account NAME     删除该账户的本地私钥文件

安全设计：
  - 私钥用隐藏输入（getpass），不回显、不进入 shell 历史、不作为命令行参数。
  - 私钥保存到 ~/.hlq/keys/<账户>.key（目录 700、文件 600），不在项目目录、不会被 git 提交。
  - accounts.yaml 里只写 secret_file 路径引用。
  - 校验只调用只读的 /info 接口，不会签名或发送任何交易。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import stat
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hlq.config import ConfigStore, load_dotenv  # noqa: E402

KEY_DIR = Path(os.environ.get("HLQ_KEY_DIR", Path.home() / ".hlq" / "keys"))
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
KEY_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


def c(text: str, color: str) -> str:
    codes = {"g": "32", "r": "31", "y": "33", "b": "36", "dim": "2"}
    return f"\033[{codes[color]}m{text}\033[0m" if sys.stdout.isatty() else text


def ask(prompt: str, default: str | None = None, validator=None, err: str = "格式不正确") -> str:
    while True:
        tip = f" [{default}]" if default else ""
        v = input(f"{prompt}{tip}: ").strip()
        if not v and default is not None:
            v = default
        if validator is None or validator(v):
            return v
        print(c(f"  ✗ {err}", "r"))


def yes(prompt: str, default: bool = False) -> bool:
    d = "Y/n" if default else "y/N"
    v = input(f"{prompt} ({d}): ").strip().lower()
    return default if not v else v in ("y", "yes", "是")


def info_post(api_url: str, body: dict):
    req = urllib.request.Request(api_url.rstrip("/") + "/info", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def derive_address(key: str) -> str:
    from eth_account import Account
    return Account.from_key(key).address


def key_path(account: str) -> Path:
    return KEY_DIR / f"{account}.key"


def save_key(account: str, key: str) -> Path:
    KEY_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(KEY_DIR, 0o700)
    p = key_path(account)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.chmod(p, 0o600)
    return p


# ------------------------------------------------------------------ 校验
def verify(store: ConfigStore, name: str) -> bool:
    acct = store.get_account(name)
    if not acct:
        print(c(f"✗ 账户 {name} 不存在", "r"))
        return False
    print(c(f"\n== 校验账户 {name}（{acct.network}，{acct.api_url}）==", "b"))
    try:
        key = acct.load_secret()
    except RuntimeError as e:
        print(c(f"✗ {e}", "r"))
        return False
    agent = derive_address(key)
    main = acct.account_address
    print(f"  主钱包地址      : {main}")
    if acct.vault_address:
        print(f"  子账户/Vault    : {acct.vault_address}")
    print(f"  私钥对应地址    : {agent}")
    ok = True
    if not ADDR_RE.match(main or ""):
        print(c("  ✗ 主钱包地址格式错误", "r"))
        return False
    if agent.lower() == main.lower():
        print(c("  ⚠ 你录入的是【主钱包私钥】。强烈建议改用 API 钱包私钥（app.hyperliquid.xyz/API 生成），"
                "API 钱包只能交易、不能提现。", "y"))
    else:
        try:
            agents = info_post(acct.api_url, {"type": "extraAgents", "user": main}) or []
            hit = next((a for a in agents if a.get("address", "").lower() == agent.lower()), None)
            if hit:
                import time
                vu = hit.get("validUntil")
                left = (vu / 1000 - time.time()) / 86400 if vu else None
                print(c(f"  ✓ API 钱包已授权（名称: {hit.get('name') or '-'}"
                        f"{'，剩余 %.0f 天' % left if left is not None else ''}）", "g"))
                if left is not None and left < 7:
                    print(c("  ⚠ API 钱包即将过期，请到官网续期/重新生成", "y"))
            else:
                print(c("  ✗ 该私钥地址不在主钱包已授权的 API 钱包列表中"
                        "（检查：主钱包地址是否填对 / 网络是否正确 / 是否已在官网授权）", "r"))
                if agents:
                    print(c("    已授权列表: " + ", ".join(a.get("address", "") for a in agents), "dim"))
                ok = False
        except Exception as e:  # noqa: BLE001
            print(c(f"  ⚠ 查询授权列表失败（网络问题？）: {e}", "y"))
    # 权益（只读）
    try:
        q = acct.query_address
        total = 0.0
        dexs = store.settings.get("universe", {}).get("dexs", ["xyz"])
        for dex in [""] + list(dexs):
            try:
                st = info_post(acct.api_url, {"type": "clearinghouseState", "user": q, "dex": dex})
            except Exception:  # noqa: BLE001  该网络上可能不存在此 DEX
                print(c(f"  - DEX {dex} 在 {acct.network} 上不可用，跳过", "dim"))
                continue
            v = float(st.get("marginSummary", {}).get("accountValue", 0) or 0)
            npos = len(st.get("assetPositions", []))
            if v or npos:
                print(f"  永续账户[{dex or '主DEX'}] 权益 ${v:,.2f}，持仓 {npos} 个")
            total += v
        spot = info_post(acct.api_url, {"type": "spotClearinghouseState", "user": q})
        usdc = next((float(b["total"]) for b in spot.get("balances", []) if b.get("coin") == "USDC"), 0.0)
        print(f"  现货 USDC        : ${usdc:,.2f}")
        try:
            mode = info_post(acct.api_url, {"type": "userAbstraction", "user": q})
            print(f"  账户抽象模式    : {mode}")
            if mode in ("disabled", "default", None) and total == 0 and usdc > 0:
                print(c("  ⚠ HIP-3 美股永续需要抵押品在对应 DEX：可执行 `make abstraction ACCOUNT=...` "
                        "开启 unifiedAccount，或手动把 USDC 转入 xyz DEX", "y"))
        except Exception:  # noqa: BLE001
            pass
        if total == 0 and usdc == 0:
            print(c("  ⚠ 账户没有资金", "y"))
    except Exception as e:  # noqa: BLE001
        print(c(f"  ⚠ 查询权益失败: {e}", "y"))
    print(c("  ✓ 校验通过" if ok else "  ✗ 校验未通过", "g" if ok else "r"))
    return ok


# ------------------------------------------------------------------ 添加
def add(store: ConfigStore, name: str | None) -> None:
    print(c("\n== 添加 / 更新交易账户 ==", "b"))
    print(c("提示：请先在 https://app.hyperliquid.xyz/API 用主钱包授权一个 API 钱包，并复制其私钥。\n"
            "      API 钱包只能下单、不能提现，比直接使用主钱包私钥安全得多。", "dim"))
    existing = [a.name for a in store.accounts(include_disabled=True)]
    if existing:
        print(c(f"已有账户: {', '.join(existing)}", "dim"))
    name = name or ask("账户名称（字母数字_-）", None, lambda v: bool(re.match(r"^[A-Za-z0-9_.-]{1,64}$", v)))
    old = store.get_account(name)
    old_raw = old.raw if old else {}
    network = ask("网络 mainnet / testnet", old_raw.get("network", "mainnet"), lambda v: v in ("mainnet", "testnet"))
    old_main = str(old_raw.get("account_address", ""))
    main = ask("主钱包地址（资金所在地址 0x...）", old_main if ADDR_RE.match(old_main) and int(old_main, 16) else None,
               lambda v: bool(ADDR_RE.match(v)), "需要 0x 开头的 42 位地址")
    vault = ask("子账户 / Vault 地址（没有直接回车）", old_raw.get("vault_address") or "",
                lambda v: v == "" or bool(ADDR_RE.match(v)), "需要 0x 开头的 42 位地址")

    kp = key_path(name)
    if kp.exists() and not yes(f"已存在私钥文件 {kp}，是否覆盖", False):
        key = kp.read_text().strip()
    else:
        while True:
            key = getpass.getpass("API 钱包私钥（输入不显示，0x 开头 64 位十六进制）: ").strip()
            if KEY_RE.match(key):
                key = key if key.startswith("0x") else "0x" + key
                break
            print(c("  ✗ 私钥格式不正确", "r"))
        addr = derive_address(key)
        print(f"  私钥对应地址: {c(addr, 'b')}")
        if addr.lower() == main.lower():
            print(c("  ⚠ 这是主钱包私钥！建议使用 API 钱包私钥。", "y"))
            if not yes("仍然继续使用主钱包私钥", False):
                print("已取消")
                return
        p = save_key(name, key)
        print(c(f"  ✓ 私钥已保存到 {p}（权限 600）", "g"))

    profiles = list(store.profiles) or ["conservative", "neutral", "aggressive"]
    profile = ask(f"风险档位 {'/'.join(profiles)}", old_raw.get("profile", "conservative"), lambda v: v in profiles)
    strategies = list(store.strategies)
    print(c(f"可用策略: {', '.join(strategies)}", "dim"))
    fallback = ["trend_structure"] if "trend_structure" in strategies else strategies[:1]
    default_strats = ",".join(old_raw.get("strategies") or fallback)
    strats = ask("使用的策略（逗号分隔）", default_strats,
                 lambda v: all(s.strip() in strategies for s in v.split(",") if s.strip()), "包含未知策略")
    dry = yes("先以模拟盘运行（dry_run，不发真实订单）", old_raw.get("dry_run", True))
    enabled = yes("启用该账户", old_raw.get("enabled", True))

    d = {
        "name": name, "enabled": enabled, "network": network, "dry_run": dry,
        "account_address": main, "secret_file": str(kp), "profile": profile,
        "strategies": [s.strip() for s in strats.split(",") if s.strip()],
    }
    if vault:
        d["vault_address"] = vault
    if old_raw.get("secret_env"):
        d["secret_env"] = None
    store.upsert_account({k: v for k, v in d.items() if v is not None or k == "secret_env"})
    print(c(f"  ✓ 已写入 config/accounts.yaml（运行中的引擎会自动热加载）", "g"))
    if yes("现在在线校验该账户", True):
        verify(store, name)


def list_accounts(store: ConfigStore) -> None:
    rows = []
    for a in store.accounts(include_disabled=True):
        try:
            key = a.load_secret()
            agent = derive_address(key)
            status = c("已配置", "g")
            if agent.lower() == (a.account_address or "").lower():
                status = c("主钱包私钥⚠", "y")
        except RuntimeError:
            agent, status = "-", c("未配置", "r") if not a.dry_run else c("未配置(模拟盘可不填)", "dim")
        rows.append((a.name, "启用" if a.enabled else "停用", "模拟" if a.dry_run else c("实盘", "y"),
                     a.network, a.profile or "-", (a.account_address or "-")[:12] + "…", agent[:12] + "…" if agent != "-" else "-",
                     status, ",".join(a.strategies)))
    hdr = ("账户", "状态", "模式", "网络", "档位", "主钱包", "API钱包", "私钥", "策略")
    print(" | ".join(hdr))
    print("-" * 110)
    for r in rows:
        print(" | ".join(str(x) for x in r))


def remove(store: ConfigStore, name: str) -> None:
    p = key_path(name)
    if p.exists():
        if yes(f"确认删除私钥文件 {p}", False):
            p.unlink()
            print(c("  ✓ 已删除（accounts.yaml 中的账户配置保留，可用控制 API 或手动删除）", "g"))
    else:
        print(c(f"  未找到 {p}", "y"))


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser(description="Hyperliquid 账户与私钥配置")
    ap.add_argument("cmd", choices=["add", "list", "verify", "remove"])
    ap.add_argument("--account")
    a = ap.parse_args()
    store = ConfigStore()
    try:
        if a.cmd == "add":
            add(store, a.account)
        elif a.cmd == "list":
            list_accounts(store)
        elif a.cmd == "verify":
            if not a.account:
                sys.exit("需要 ACCOUNT=账户名")
            sys.exit(0 if verify(store, a.account) else 1)
        elif a.cmd == "remove":
            if not a.account:
                sys.exit("需要 ACCOUNT=账户名")
            remove(store, a.account)
    except (KeyboardInterrupt, EOFError):
        print("\n已取消")


if __name__ == "__main__":
    main()
