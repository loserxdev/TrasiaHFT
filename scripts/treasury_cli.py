"""资金查询 / HIP-3 保证金划转命令行（由 Makefile 调用）。
  python scripts/treasury_cli.py balances --account X
  python scripts/treasury_cli.py fund --account X --to xyz --usd 100 [--from spot] [--yes]
  python scripts/treasury_cli.py ensure --account X --to xyz --usd 100     # 不足才补（统一账户模式下自动跳过）
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hlq.config import ConfigStore, load_dotenv  # noqa: E402
from hlq.market import InfoClient  # noqa: E402
from hlq.treasury import agent_send_asset, balances, ensure_dex_collateral  # noqa: E402


def main():
    load_dotenv()
    ap = argparse.ArgumentParser(description="资金查询与 HIP-3 保证金划转")
    ap.add_argument("cmd", choices=["balances", "fund", "ensure"])
    ap.add_argument("--account", required=True)
    ap.add_argument("--to", default="xyz", help="目标：xyz 等 HIP-3 DEX / '' 主DEX / spot")
    ap.add_argument("--from", dest="src", default="", help="来源：'' 主DEX（默认）/ spot / xyz")
    ap.add_argument("--usd", type=float, default=0)
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()
    store = ConfigStore()
    acct = store.get_account(a.account)
    if not acct:
        sys.exit(f"账户 {a.account} 不存在")
    info = InfoClient(acct.api_url)
    if a.cmd == "balances":
        b = balances(info, acct.query_address, store.settings.get("universe", {}).get("dexs", ["xyz"]))
        print(f"账户 {acct.name}（{acct.query_address}）模式: {b['abstraction']}")
        print(f"  现货 USDC: ${b['spot_usdc']:,.2f}")
        for d, v in b["perp"].items():
            print(f"  永续[{d or '主DEX'}] 权益 ${v['value']:,.2f}  可用 ${v['withdrawable']:,.2f}  持仓 {v['positions']}")
        return
    if a.usd <= 0:
        sys.exit("--usd 必须大于 0")
    if acct.dry_run:
        sys.exit("模拟盘账户不需要划转")
    if a.cmd == "ensure":
        print(ensure_dex_collateral(acct, a.to, a.usd, info, a.src))
        return
    if not a.yes and input(f"确认划转 {a.usd} USDC：{a.src or '主DEX'} → {a.to or '主DEX'}？输入 YES: ").strip() != "YES":
        sys.exit("已取消")
    print(agent_send_asset(acct, a.src, a.to, a.usd, info))


if __name__ == "__main__":
    main()
