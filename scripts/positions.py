"""查看具体持仓与盈亏（不需要启动引擎；实盘只读查询交易所，模拟盘读本地状态）。

  python scripts/positions.py                       # 所有启用的账户
  python scripts/positions.py --account live-main   # 指定账户
  python scripts/positions.py --watch 10            # 每 10 秒刷新
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hlq import sessions, timeutil  # noqa: E402
from hlq.config import ConfigStore, load_dotenv  # noqa: E402
from hlq.ledger import Ledger  # noqa: E402
from hlq.market import InfoClient, MarketData  # noqa: E402

G, R, Y, B, D, X = "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    G = R = Y = B = D = X = ""


def money(v: float, sign: bool = True) -> str:
    if v is None:
        return "-"
    s = f"{v:+,.2f}" if sign else f"{v:,.2f}"
    return (G if v > 0 else R if v < 0 else "") + s + X if sign else s


def pct(v: float | None) -> str:
    if v is None:
        return "-"
    return (G if v > 0 else R if v < 0 else "") + f"{v:+.2f}%" + X


def wlen(s: str) -> int:
    import re
    s = re.sub(r"\033\[[0-9;]*m", "", s)
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)


def table(headers: list[str], rows: list[list[str]]) -> None:
    w = [max(wlen(h), *(wlen(r[i]) for r in rows)) if rows else wlen(h) for i, h in enumerate(headers)]
    print("  " + "  ".join(h + " " * (w[i] - wlen(h)) for i, h in enumerate(headers)))
    print("  " + "  ".join("─" * x for x in w))
    for r in rows:
        print("  " + "  ".join(c + " " * (w[i] - wlen(c)) for i, c in enumerate(r)))


def fmt_px(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "-"
    return f"{v:,.4f}".rstrip("0").rstrip(".") if v < 1000 else f"{v:,.2f}"


def hold_str(ms: int | None) -> str:
    if not ms:
        return "-"
    m = (time.time() * 1000 - ms) / 60000
    if m < 60:
        return f"{m:.0f}分"
    if m < 1440:
        return f"{m / 60:.1f}时"
    return f"{m / 1440:.1f}天"


def triggers_by_coin(orders: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for o in orders:
        if not o.get("isTrigger"):
            continue
        t = str(o.get("orderType", ""))
        kind = "tp" if "Take Profit" in t or o.get("tpsl") == "tp" else "sl"
        out.setdefault(o.get("coin"), {}).setdefault(kind, []).append(o.get("triggerPx"))
    return out


def realized(ledger: Ledger) -> dict:
    rows = ledger.trades()
    today = sessions.trading_day(int(time.time() * 1000))
    cutoff7 = time.time() - 7 * 86400
    from datetime import datetime
    r = {"today": 0.0, "today_n": 0, "d7": 0.0, "all": 0.0, "n": len(rows), "fees": 0.0, "funding": 0.0}
    for t in rows:
        r["all"] += t["net_pnl"]
        r["fees"] += t["entry_fee"] + t["exit_fee"]
        r["funding"] += t["funding"]
        if t.get("trading_day") == today:
            r["today"] += t["net_pnl"]
            r["today_n"] += 1
        try:
            if datetime.fromisoformat(t["closed_utc"]).timestamp() >= cutoff7:
                r["d7"] += t["net_pnl"]
        except (KeyError, ValueError):
            pass
    return r


def show_account(store: ConfigStore, acct, md: MarketData, dexs: list[str]) -> None:
    state_dir = ROOT / store.settings.get("engine", {}).get("state_dir", "state")
    mode = f"{Y}实盘{X}" if not acct.dry_run else "模拟"
    print(f"\n{B}■ {acct.name}{X}  [{mode}·{acct.network}·{acct.profile or '-'}]  "
          f"{D}{acct.query_address if not acct.dry_run else ''}{X}")
    try:
        if acct.dry_run:
            from hlq.executor_paper import PaperExecutor
            cap = acct.risk.paper_capital_usd or 10000
            ex = PaperExecutor(acct.name, md, store.costs, cap, state_dir)
        else:
            from hlq.executor_live import LiveExecutor
            ex = LiveExecutor(acct, md, store.costs, dexs)
            cap = None
        equity = ex.equity()
        poss = ex.positions()
        orders = ex.open_orders()
    except Exception as e:  # noqa: BLE001
        print(f"  {R}查询失败：{e}{X}")
        return

    ledger = Ledger(acct.name, state_dir, dry_run=acct.dry_run)
    trig = triggers_by_coin(orders)
    rows, upnl_total, notional_total, margin_total = [], 0.0, 0.0, 0.0
    for coin, p in sorted(poss.items()):
        try:
            px = md.price(coin)
        except KeyError:
            px = p.entry_px
        size = abs(p.szi)
        notional = size * px
        lev = p.leverage or 1
        margin = p.margin_used or (size * p.entry_px / lev)
        upnl = p.unrealized_pnl if p.unrealized_pnl is not None else (px - p.entry_px) * p.szi
        chg = (px / p.entry_px - 1) * 100 * (1 if p.szi > 0 else -1) if p.entry_px else None
        roe = upnl / margin * 100 if margin else None
        ot = ledger.open.get(coin)
        t = trig.get(coin, {})
        sl = ",".join(fmt_px(x) for x in t.get("sl", [])) or (fmt_px(ot.sl) if ot else f"{R}无{X}")
        tp = ",".join(fmt_px(x) for x in t.get("tp", [])) or (fmt_px(ot.tp) if ot and ot.tp else "-")
        rows.append([coin, (G + "多" if p.szi > 0 else R + "空") + X, f"{size:g}", fmt_px(p.entry_px), fmt_px(px),
                     f"{notional:,.2f}", money(upnl), pct(chg), pct(roe), f"{lev}x",
                     fmt_px(p.liquidation_px) if p.liquidation_px else "-", sl, tp,
                     hold_str(ot.opened_ms if ot else None), ot.strategy if ot else "-"])
        upnl_total += upnl
        notional_total += notional
        margin_total += margin

    if rows:
        table(["品种", "方向", "数量", "开仓价", "现价", "名义USD", "浮动盈亏", "涨跌", "保证金收益率",
               "杠杆", "强平价", "止损", "止盈", "持仓", "策略"], rows)
    else:
        print(f"  {D}当前无持仓{X}")
    others = [o for o in orders if o.get("coin") not in poss]
    if others:
        print(f"  {Y}⚠ 无持仓品种上有 {len(others)} 张挂单：{', '.join(sorted({o.get('coin') for o in others}))}{X}")

    r = realized(ledger)
    line = f"\n  账户权益 {B}${equity:,.2f}{X}"
    if cap:
        line += f"（初始 ${cap:,.0f}，总收益 {pct((equity / cap - 1) * 100)}）"
    if equity:
        line += f"   持仓名义 ${notional_total:,.2f}（{notional_total / equity:.2f}x 权益）"
    print(line)
    print(f"  浮动盈亏 {money(upnl_total)}   今日已实现 {money(r['today'])}（{r['today_n']} 笔）"
          f"   近7天 {money(r['d7'])}   累计已实现 {money(r['all'])}（{r['n']} 笔，手续费 {r['fees']:.2f}，"
          f"资金费 {r['funding']:+.2f}）")
    print(f"  今日合计（已实现+浮动）{money(r['today'] + upnl_total)}")


def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser(description="查看具体持仓与盈亏")
    ap.add_argument("--account")
    ap.add_argument("--all", action="store_true", help="包含未启用账户")
    ap.add_argument("--watch", type=float, default=0, help="每 N 秒刷新")
    a = ap.parse_args()
    logging.basicConfig(level=logging.ERROR)
    store = ConfigStore()
    timeutil.configure(store.settings.get("display_timezone"))
    sessions.configure(store.settings.get("market_hours"))
    accts = [x for x in store.accounts(include_disabled=a.all or bool(a.account))
             if not a.account or x.name == a.account]
    if not accts:
        sys.exit(f"找不到账户 {a.account}" if a.account else "没有启用的账户")
    dexs = store.settings.get("universe", {}).get("dexs", ["xyz"])
    mds: dict[str, MarketData] = {}
    while True:
        if a.watch:
            os.system("clear")
        print(f"════ 持仓与盈亏  {timeutil.now_str()}  美股时段：{sessions.session_at(int(time.time() * 1000))} ════")
        for acct in accts:
            md = mds.get(acct.api_url)
            if md is None:
                md = mds[acct.api_url] = MarketData(InfoClient(acct.api_url))
            try:
                md.refresh(dexs if acct.network == "mainnet" else None)
            except Exception as e:  # noqa: BLE001
                print(f"{R}行情刷新失败：{e}{X}")
            show_account(store, acct, md, dexs)
        if not a.watch:
            print(f"\n{D}明细：make pnl ACCOUNT=账户名   实时刷新：make positions ARGS='--watch 10'{X}")
            break
        time.sleep(a.watch)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
