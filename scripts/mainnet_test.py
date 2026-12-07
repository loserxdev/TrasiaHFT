"""主网最小金额实盘测试：验证 下单 → 交易所原生止损/止盈 → 移动止损 → 平仓 → 账本 全链路。

用法（务必先 `make key ACCOUNT=xxx` 并 `make verify ACCOUNT=xxx` 通过）：
  make mainnet-test ACCOUNT=live-main                       # 默认 xyz:NVDA，约 $12 名义，1x 杠杆
  make mainnet-test ACCOUNT=live-main ARGS='--coin xyz:TSLA --usd 15 --side short'
  make mainnet-test ACCOUNT=live-main ARGS='--transfer-test' # 额外测试 1 USDC 主DEX→xyz→主DEX 划转

安全措施：
  - 名义金额上限 $50（硬编码），杠杆默认 1x；执行前打印计划并要求输入 YES 确认（--yes 跳过）；
  - 该品种已有仓位或挂单时拒绝执行；
  - 任何一步失败都会执行紧急清理：市价平仓 + 撤销该品种全部挂单；
  - 全程写入账本 state/ledger/<账户>/。
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hlq import sessions, timeutil  # noqa: E402
from hlq.config import ConfigStore, load_dotenv  # noqa: E402
from hlq.ledger import Ledger  # noqa: E402
from hlq.market import InfoClient, MarketData  # noqa: E402
from hlq.rounding import round_sz  # noqa: E402

MAX_NOTIONAL = 50.0
log = logging.getLogger("hlq.mainnet_test")


def step(n, msg):
    print(f"\n[{timeutil.now_str()}] ── 步骤 {n}：{msg}")


def ok(msg):
    print(f"   ✓ {msg}")


def fail(msg):
    print(f"   ✗ {msg}")


def find_triggers(ex, coin):
    oo = [o for o in ex.open_orders() if o.get("coin") == coin]
    sl = [o for o in oo if o.get("isTrigger") and "Stop" in str(o.get("orderType", ""))]
    tp = [o for o in oo if o.get("isTrigger") and "Take Profit" in str(o.get("orderType", ""))]
    return oo, sl, tp


def main() -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description="主网最小金额实盘链路测试")
    ap.add_argument("--account", required=True)
    ap.add_argument("--coin", default="xyz:NVDA")
    ap.add_argument("--usd", type=float, default=12.0, help="名义金额（≥10，≤50）")
    ap.add_argument("--side", choices=["long", "short"], default="long")
    ap.add_argument("--leverage", type=int, default=1)
    ap.add_argument("--sl-pct", type=float, default=5.0)
    ap.add_argument("--tp-pct", type=float, default=5.0)
    ap.add_argument("--hold-seconds", type=float, default=5.0)
    ap.add_argument("--transfer-test", action="store_true")
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.setFormatter(timeutil.DisplayTZFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    store = ConfigStore()
    timeutil.configure(store.settings.get("display_timezone"))
    acct = store.get_account(a.account)
    if not acct:
        print(f"账户 {a.account} 不存在（先 make key ACCOUNT={a.account}）")
        return 2
    if acct.network != "mainnet":
        print(f"账户网络为 {acct.network}，本脚本只用于主网")
        return 2
    if not (10 <= a.usd <= MAX_NOTIONAL):
        print(f"名义金额需在 $10 ~ ${MAX_NOTIONAL:.0f} 之间")
        return 2

    info = InfoClient(acct.api_url)
    md = MarketData(info)
    dex = a.coin.split(":")[0] if ":" in a.coin else ""
    md.refresh([dex] if dex else None)
    asset = md.asset(a.coin)
    px = asset.px
    is_long = a.side == "long"
    size = round_sz(a.usd / px, asset.sz_decimals)
    if size * px < 10:
        size = round_sz((10.5 / px) + 10 ** -asset.sz_decimals, asset.sz_decimals)
    sl = px * (1 - a.sl_pct / 100) if is_long else px * (1 + a.sl_pct / 100)
    tp = px * (1 + a.tp_pct / 100) if is_long else px * (1 - a.tp_pct / 100)
    sess = sessions.session_at(int(time.time() * 1000))

    from hlq.treasury import balances
    bal = balances(info, acct.query_address, [dex])
    print("\n════════ 主网实盘测试计划 ════════")
    print(f"  账户        : {acct.name}（{acct.query_address}）")
    print(f"  当前美股时段 : {sess}   时间 {timeutil.now_str()}")
    print(f"  品种        : {a.coin}（资产ID {asset.asset_id}，最大杠杆 {asset.max_leverage}x，"
          f"{'仅逐仓' if asset.only_isolated else '可全仓'}）")
    print(f"  方向/数量   : {'做多' if is_long else '做空'} {size}（≈ ${size * px:.2f}），杠杆 {a.leverage}x")
    print(f"  止损 / 止盈 : {sl:.4f} / {tp:.4f}（±{a.sl_pct}% / {a.tp_pct}%）")
    print(f"  账户模式    : {bal.get('abstraction')}，现货 USDC ${bal['spot_usdc']:.2f}，"
          + "，".join(f"{d or '主DEX'} ${v['value']:.2f}" for d, v in bal["perp"].items()))
    print("  流程        : 开仓 → 检查交易所止损/止盈单 → 移动止损 → 平仓 → 检查清理 → 账本")
    if sess in ("break", "closed"):
        print("  ⚠ 当前为美股休市时段，流动性差、价差大，建议在开市时段测试")
    if not a.yes and input("\n确认在主网执行以上真实交易？输入 YES 继续: ").strip() != "YES":
        print("已取消")
        return 1

    from hlq.executor_live import LiveExecutor
    ex = LiveExecutor(acct, md, store.costs, [dex] if dex else [])
    ledger = Ledger(acct.name, ROOT / "state", dry_run=False)
    results = []
    opened = False

    def cleanup(reason):
        print(f"\n   !! 紧急清理（{reason}）：平仓并撤销 {a.coin} 全部挂单")
        try:
            pos = ex.positions().get(a.coin)
            if pos and abs(pos.szi) > 0:
                r = ex.close_position(a.coin, None, f"测试清理：{reason}")
                print(f"      平仓：{'成功' if r.ok else r.error}")
            ex.cancel_all(a.coin)
            print("      已撤单")
        except Exception as e:  # noqa: BLE001
            print(f"      清理异常：{e} —— 请立即到官网手动检查 {a.coin} 仓位与挂单！")

    try:
        step(0, "前置检查")
        if a.coin in ex.positions():
            fail(f"{a.coin} 已有仓位，为避免干扰真实仓位，测试终止")
            return 3
        if [o for o in ex.open_orders() if o.get("coin") == a.coin]:
            fail(f"{a.coin} 已有挂单，测试终止")
            return 3
        eq0 = ex.equity()
        ok(f"无仓位/挂单，账户权益 ${eq0:.2f}")

        if a.transfer_test:
            step("T", "agentSendAsset 划转测试：1 USDC 主DEX → xyz → 主DEX")
            from hlq.treasury import agent_send_asset
            r1 = agent_send_asset(acct, "", dex, 1.0, info)
            (ok if r1["ok"] else fail)(f"主DEX → {dex}：{r1['response']}")
            if r1["ok"]:
                time.sleep(2)
                r2 = agent_send_asset(acct, dex, "", 1.0, info)
                (ok if r2["ok"] else fail)(f"{dex} → 主DEX：{r2['response']}")
            results.append(("划转", r1["ok"]))

        step(1, f"开仓（IOC 市价 + 交易所原生 SL/TP）")
        t0 = time.time()
        r = ex.open_position(a.coin, is_long, size, sl, tp, a.leverage)
        if not r.ok:
            fail(f"开仓失败：{r.error}")
            results.append(("开仓", False))
            return 4
        opened = True
        ok(f"成交 {r.filled_sz} @ {r.avg_px}（耗时 {time.time() - t0:.2f}s），SL oid={r.sl_oid} TP oid={r.tp_oid}")
        fee = r.filled_sz * r.avg_px * ex_fee_rate(store, asset)
        ledger.record_open(a.coin, a.side, r.filled_sz, r.avg_px, sl, tp, "mainnet_test", ref_px=px, fee=fee,
                           leverage=a.leverage, equity_before=eq0, signal_reason="主网链路测试")
        results.append(("开仓", True))

        step(2, "检查交易所侧仓位与止损/止盈触发单")
        time.sleep(1.5)
        pos = ex.positions().get(a.coin)
        if not pos:
            fail("交易所未查到仓位")
            results.append(("仓位", False))
        else:
            ok(f"仓位 szi={pos.szi} 入场 {pos.entry_px} 杠杆 {pos.leverage} 强平价 {pos.liquidation_px}")
            results.append(("仓位", True))
        _, sls, tps = find_triggers(ex, a.coin)
        (ok if sls else fail)(f"止损单 {len(sls)} 张：" + "; ".join(f"oid={o['oid']} 触发价={o.get('triggerPx')}" for o in sls))
        (ok if tps else fail)(f"止盈单 {len(tps)} 张：" + "; ".join(f"oid={o['oid']} 触发价={o.get('triggerPx')}" for o in tps))
        results.append(("止损单", bool(sls)))
        results.append(("止盈单", bool(tps)))

        step(3, "移动止损（先挂新单再撤旧单）")
        new_sl = r.avg_px * (1 - (a.sl_pct - 1) / 100) if is_long else r.avg_px * (1 + (a.sl_pct - 1) / 100)
        old_oid = sls[0]["oid"] if sls else r.sl_oid
        r3 = ex.replace_stop(a.coin, is_long, r.filled_sz, new_sl, old_oid)
        time.sleep(1.5)
        _, sls2, _ = find_triggers(ex, a.coin)
        moved = r3.ok and any(abs(float(o.get("triggerPx") or 0) - new_sl) / new_sl < 0.002 for o in sls2)
        (ok if moved else fail)(f"新止损 {new_sl:.4f}：{'成功' if r3.ok else r3.error}；当前止损单 "
                                + "; ".join(f"{o.get('triggerPx')}" for o in sls2))
        if moved:
            ledger.record_stop_move(a.coin, new_sl, "主网测试移动止损")
        results.append(("移动止损", moved))
        if len(sls2) > 1:
            print(f"   ⚠ 存在 {len(sls2)} 张止损单（旧单未撤？）")

        step(4, f"持有 {a.hold_seconds:.0f} 秒后平仓")
        time.sleep(a.hold_seconds)
        rc = ex.close_position(a.coin, None, "主网测试平仓")
        (ok if rc.ok else fail)(f"平仓：{'成交 %s @ %s' % (rc.filled_sz, rc.avg_px) if rc.ok else rc.error}")
        results.append(("平仓", rc.ok))
        if rc.ok:
            opened = False
            eq1 = ex.equity()
            ledger.record_close(a.coin, rc.avg_px, None, "主网测试平仓",
                                fee=rc.filled_sz * rc.avg_px * ex_fee_rate(store, asset), ref_px=md.price(a.coin),
                                equity_after=eq1)

        step(5, "检查清理（无仓位、无残留触发单）")
        time.sleep(1.5)
        left_pos = ex.positions().get(a.coin)
        left_oo = [o for o in ex.open_orders() if o.get("coin") == a.coin]
        clean = not left_pos and not left_oo
        (ok if clean else fail)(f"残留仓位 {bool(left_pos)}，残留挂单 {len(left_oo)}")
        if left_oo:
            ex.cancel_all(a.coin)
        results.append(("清理", clean))

        step(6, "从交易所同步成交与手续费到账本")
        try:
            s = ledger.sync_from_exchange(info.post, acct.query_address, lookback_days=1)
            ok(f"{s}")
        except Exception as e:  # noqa: BLE001
            fail(f"同步失败：{e}")
    except KeyboardInterrupt:
        cleanup("用户中断")
        return 130
    except Exception as e:  # noqa: BLE001
        log.exception("测试异常")
        cleanup(f"异常 {e}")
        return 5
    finally:
        if opened:
            cleanup("流程未正常平仓")
        print("\n════════ 测试结果 ════════")
        for name, passed in results:
            print(f"  {'✓' if passed else '✗'} {name}")
        print(f"  账本：state/ledger/{acct.name}/  （make pnl ACCOUNT={acct.name}）")
    return 0 if results and all(p for _, p in results) else 6


def ex_fee_rate(store, asset) -> float:
    from hlq.fees import FeeModel
    return FeeModel.from_costs(store.costs).taker_rate(asset)


if __name__ == "__main__":
    sys.exit(main())
