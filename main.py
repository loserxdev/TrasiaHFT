#!/usr/bin/env python3
"""Hyperliquid HIP-3 美股永续 多账户程序化交易 —— 命令行入口。

示例：
  python main.py universe                        # 美股成交量 TOP N
  python main.py collect --intervals 1d,1h,5m,1m --loop
  python main.py backtest --strategy trend_ema,mean_revert --coins universe --intervals 1h,5m --days 30
  python main.py run                             # 启动引擎 + 实时行情 + 控制 API
  python main.py trade --account paper-main --coin xyz:NVDA --side long --usd 500 --sl-pct 2 --tp-pct 4
  python main.py close --account paper-main --all
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path

from hlq.config import ROOT, ConfigStore, load_dotenv

log = logging.getLogger("hlq.main")


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class _AccountDefault(logging.Filter):
    def filter(self, record):
        if not hasattr(record, "account"):
            record.account = "-"
        return True


def setup_logging(log_dir: Path, level: str = "INFO") -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    from hlq.timeutil import DisplayTZFormatter
    fmt = DisplayTZFormatter("%(asctime)s %(levelname)-7s [%(account)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for h in list(root.handlers):
        root.removeHandler(h)
    ch = logging.StreamHandler(sys.stdout)
    fh = RotatingFileHandler(log_dir / "hlq.log", maxBytes=20 * 1024 * 1024, backupCount=10, encoding="utf-8")
    for h in (ch, fh):
        h.setFormatter(fmt)
        h.addFilter(_AccountDefault())
        root.addHandler(h)
    for noisy in ("urllib3", "websocket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _state_dir(cfg: ConfigStore) -> Path:
    p = Path((cfg.settings.get("engine", {}) or {}).get("state_dir", "state"))
    return p if p.is_absolute() else ROOT / p


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _market(cfg: ConfigStore):
    from hlq.market import CandleStore, InfoClient, MarketData
    u = cfg.settings.get("universe", {}) or {}
    info = InfoClient(cfg.api_url(u.get("network", "mainnet")))
    md = MarketData(info)
    md.refresh(list(u.get("dexs", ["xyz"])))
    store = CandleStore(info, _state_dir(cfg) / "candles.db")
    return md, store


def _fmt_usd(x: float) -> str:
    if x >= 1e9:
        return f"${x / 1e9:.2f}B"
    if x >= 1e6:
        return f"${x / 1e6:.2f}M"
    if x >= 1e3:
        return f"${x / 1e3:.1f}K"
    return f"${x:.0f}"


def _wlen(s: str) -> int:
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)


def _table(headers: list[str], rows: list[list]) -> str:
    cells = [[str(x) for x in r] for r in rows]
    w = [max(_wlen(h), *(_wlen(r[i]) for r in cells)) if cells else _wlen(h) for i, h in enumerate(headers)]
    line = lambda r: "  ".join(c + " " * (w[i] - _wlen(c)) for i, c in enumerate(r))  # noqa: E731
    return "\n".join([line(headers), "  ".join("-" * x for x in w)] + [line(r) for r in cells])


def _api_call(cfg: ConfigStore, method: str, path: str, body: dict | None = None):
    """若引擎正在运行且控制 API 可用，则通过 API 执行（避免与引擎争夺账户锁）。返回 None 表示 API 不可用。"""
    c = cfg.settings.get("control_api", {}) or {}
    token = os.environ.get(c.get("token_env", "HLQ_API_TOKEN"), "")
    if not c.get("enabled", True) or not token:
        return None
    url = f"http://{c.get('host', '127.0.0.1')}:{c.get('port', 18787)}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        # 本机 API 不走系统代理
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except ValueError:
            return {"ok": False, "消息": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError):
        return None


def _engine_running(cfg: ConfigStore) -> bool:
    p = _state_dir(cfg) / "status.json"
    try:
        d = json.loads(p.read_text())
        return not d.get("已停止") and time.time() * 1000 - d.get("ts", 0) < 180_000
    except (OSError, ValueError):
        return False


def _pp(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------
def cmd_universe(cfg: ConfigStore, args) -> int:
    from hlq import sessions
    from hlq.universe import UniverseManager
    sessions.configure(cfg.settings.get("market_hours"))
    md, store = _market(cfg)
    ucfg = cfg.settings.get("universe", {}) or {}
    um = UniverseManager(md, ucfg, _state_dir(cfg), candles=store)
    ranking = um.rank()
    # 为混合排名补齐候选日线
    for c, _ in ranking[:20]:
        try:
            store.sync(c, "1d", lookback_bars=30)
        except Exception as e:  # noqa: BLE001
            log.warning("同步 %s 日线失败: %s", c, e)
    if args.evaluate:
        if _engine_running(cfg):
            print("引擎正在运行：请用控制 API POST /universe/evaluate 强制评估（避免状态冲突）")
        else:
            um.evaluate(reason="命令行强制评估")
    ranking = um.rank()
    snap = um.snapshot()
    from hlq import timeutil
    snap["上次评估"] = timeutil.fmt(um.last_eval_ms, True) if um.last_eval_ms else None
    top = args.top or um.top_n
    rows = []
    for i, (coin, score) in enumerate(ranking[: max(top, int(um.hyst["exit_rank"]))], 1):
        a = md.assets[coin]
        st = "品种池" if coin in um.active else ("仅平仓" if coin in um.exit_only else "")
        rows.append([i, coin, _fmt_usd(a.day_vlm), _fmt_usd(score), f"{a.px:.4g}",
                     f"{a.funding * 100:.4f}%", f"{a.max_leverage}x", "是" if a.only_isolated else "否", st])
    print(f"\n美股永续 成交额排名（排名指标 {um.ranking_cfg.get('metric')}，TOP {top} 入池，"
          f"当前美股时段 {sessions.session_at(int(time.time() * 1000))}）")
    print(_table(["#", "品种", "24h成交额", "混合得分", "价格", "资金费率/h", "最大杠杆", "仅逐仓", "状态"], rows))
    print("\n品种池状态：")
    _pp({k: v for k, v in snap.items() if k != "排名"})
    if not um.active:
        print("（尚未评估：引擎首次运行时会初始化品种池，或使用 --evaluate）")
    return 0


def _collect_coins(cfg: ConfigStore, md, store, spec: str | None) -> list[str]:
    from hlq.universe import UniverseManager
    if spec and spec != "universe":
        return [c.strip() for c in spec.split(",") if c.strip()]
    um = UniverseManager(md, cfg.settings.get("universe", {}) or {}, _state_dir(cfg), candles=store)
    coins = list(um.active) + sorted(um.exit_only)
    for c, _ in um.rank()[:20]:
        if c not in coins:
            coins.append(c)
    return coins


def cmd_collect(cfg: ConfigStore, args) -> int:
    md, store = _market(cfg)
    ivs = [x.strip() for x in args.intervals.split(",") if x.strip()]
    rnd = 0
    while True:
        rnd += 1
        coins = _collect_coins(cfg, md, store, args.coins)
        total = 0
        for coin in coins:
            for iv in ivs:
                try:
                    n = store.sync(coin, iv, lookback_bars=5000)
                    total += n
                    log.info("采集 %s %s：写入 %d 根", coin, iv, n)
                except Exception as e:  # noqa: BLE001
                    log.error("采集 %s %s 失败: %s", coin, iv, e)
        log.info("第 %d 轮采集完成：%d 个品种 × %s，共写入 %d 根", rnd, len(coins), ivs, total)
        if not args.loop:
            break
        try:
            time.sleep(args.every)
            md.refresh(list((cfg.settings.get("universe", {}) or {}).get("dexs", ["xyz"])))
        except KeyboardInterrupt:
            break
        except Exception as e:  # noqa: BLE001
            log.warning("刷新行情失败: %s", e)
    from hlq import timeutil
    rows = [[c, iv, n, timeutil.fmt(a)[:16], timeutil.fmt(b)[:16]] for c, iv, n, a, b in store.coverage()]
    print(_table(["品种", "周期", "根数", f"最早({timeutil.LABEL})", f"最新({timeutil.LABEL})"], rows))
    return 0


def cmd_backtest(cfg: ConfigStore, args) -> int:
    from hlq.backtest import run_suite
    strategies = [s.strip() for s in args.strategy.split(",") if s.strip()]
    if args.coins == "universe":
        md, store = _market(cfg)
        coins = _collect_coins(cfg, md, store, "universe")[: int((cfg.settings.get("universe") or {}).get("top_n", 10))]
        print(f"使用当前品种池（注意幸存者偏差）：{coins}")
    else:
        coins = [c.strip() for c in args.coins.split(",") if c.strip()]
    ivs = [x.strip() for x in args.intervals.split(",")] if args.intervals else None
    run_suite(cfg, strategies, coins, ivs, args.days, capital=args.capital, account=args.account)
    return 0


def cmd_run(cfg: ConfigStore, args) -> int:
    from hlq.engine import Engine
    from hlq.state import LockHeld
    eng = Engine(cfg, start_api=not args.no_api)
    try:
        eng.run()
    except LockHeld as e:
        log.error("启动失败：%s（是否已有引擎在运行？）", e)
        return 2
    return 0


def _local_runner(cfg: ConfigStore, account: str):
    """引擎未运行时：本地临时启动单个账户（获取锁、对账）。"""
    from hlq.engine import Engine
    acct = cfg.get_account(account)
    if acct is None:
        raise SystemExit(f"账户 {account} 不存在")
    eng = Engine(cfg, start_feed=False, start_api=False)
    eng.refresh_market(force=True)
    from hlq.engine import AccountRunner
    r = AccountRunner(acct, eng, cfg.strategies)
    r.startup()
    eng.runners[account] = r
    return eng, r


def cmd_trade(cfg: ConfigStore, args) -> int:
    body = {"account": args.account, "coin": args.coin, "side": args.side, "size_usd": args.usd,
            "risk_pct": args.risk_pct, "sl_pct": args.sl_pct, "tp_pct": args.tp_pct, "sl": args.sl, "tp": args.tp,
            "leverage": args.leverage, "trail_pct": args.trail_pct, "force": args.force}
    body = {k: v for k, v in body.items() if v not in (None, False)}
    res = _api_call(cfg, "POST", "/trade", body)
    if res is None:
        if _engine_running(cfg):
            print("引擎正在运行但控制 API 不可用（检查 HLQ_API_TOKEN），为避免冲突不在本地下单")
            return 2
        eng, r = _local_runner(cfg, args.account)
        try:
            body.pop("account")
            res = r.manual_open(**body)
        finally:
            r.shutdown()
    _pp(res)
    return 0 if res.get("ok") else 1


def cmd_close(cfg: ConfigStore, args) -> int:
    if not args.all and not args.coin:
        print("需要 --coin 或 --all")
        return 2
    body = {"account": args.account, "coin": args.coin, "all": args.all}
    res = _api_call(cfg, "POST", "/close", body)
    if res is None:
        if _engine_running(cfg):
            print("引擎正在运行但控制 API 不可用，为避免冲突不在本地平仓")
            return 2
        eng, r = _local_runner(cfg, args.account)
        try:
            res = r.manual_close(args.coin, args.all)
        finally:
            r.shutdown()
    _pp(res)
    return 0 if res.get("ok") else 1


def cmd_status(cfg: ConfigStore, args) -> int:
    from hlq import sessions
    sessions.configure(cfg.settings.get("market_hours"))
    p = _state_dir(cfg) / "status.json"
    print(f"当前美股时段：{sessions.session_at(int(time.time() * 1000))}")
    if not p.exists():
        print("尚无 status.json（引擎未运行过）")
        return 1
    d = json.loads(p.read_text())
    age = time.time() - d.get("ts", 0) / 1000
    state = "已停止" if d.get("已停止") else ("运行中" if age < 180 else "疑似宕机（心跳超时）")
    print(f"引擎状态：{state}（心跳 {age:.0f} 秒前）")
    _pp(d)
    k = _state_dir(cfg) / "KILL"
    if k.exists():
        print(f"KILL 文件存在：{k.read_text().strip()}")
    return 0


def cmd_accounts(cfg: ConfigStore, args) -> int:
    rows = []
    for a in cfg.accounts(include_disabled=True):
        v = a.public_view()
        rows.append([a.name, "是" if a.enabled else "否", "模拟" if a.dry_run else "实盘", a.network,
                     a.account_address[:10] + "…" if len(a.account_address) > 12 else a.account_address,
                     (a.vault_address or "-")[:12], a.secret_env or a.secret_file or "-",
                     "已配置" if v["secret_configured"] else "未配置", ",".join(a.strategies)])
    print(_table(["账户", "启用", "模式", "网络", "地址", "子账户/Vault", "私钥来源", "私钥", "策略"], rows))
    return 0


def cmd_kill(cfg: ConfigStore, args) -> int:
    sd = _state_dir(cfg)
    sd.mkdir(parents=True, exist_ok=True)
    from hlq import timeutil
    stamp = timeutil.now_str()
    (sd / "KILL").write_text(f"{stamp} 命令行\n")
    if args.close:
        (sd / "KILL_CLOSE").write_text(f"{stamp} 命令行\n")
    print("已写入 KILL" + ("_CLOSE（引擎下一轮将全部平仓）" if args.close else "：所有账户停止开新仓") +
          ("" if _engine_running(cfg) else "（注意：引擎当前未运行，下次启动时生效）"))
    return 0


def cmd_unkill(cfg: ConfigStore, args) -> int:
    for n in ("KILL", "KILL_CLOSE"):
        (_state_dir(cfg) / n).unlink(missing_ok=True)
    print("已解除 KILL")
    return 0


def cmd_pnl(cfg: ConfigStore, args) -> int:
    from hlq.ledger import Ledger
    from hlq.market import InfoClient
    accts = cfg.accounts(include_disabled=True)
    if args.account:
        accts = [a for a in accts if a.name == args.account]
        if not accts:
            print(f"账户 {args.account} 不存在")
            return 2
    for a in accts:
        led = Ledger(a.name, _state_dir(cfg), a.dry_run)
        if args.sync:
            if a.dry_run:
                print(f"[{a.name}] 模拟盘账户无需同步，直接显示本地账本")
            else:
                info = InfoClient(a.api_url or cfg.api_url(a.network))
                try:
                    res = led.sync_from_exchange(info.post, a.query_address,
                                                 lookback_days=args.days or 30)
                    print(f"[{a.name}] 交易所同步完成：")
                    _pp(res)
                except Exception as e:  # noqa: BLE001
                    print(f"[{a.name}] 同步失败：{e}")
        led.print_report(args.days)
    return 0


def cmd_calibrate(cfg: ConfigStore, args) -> int:
    try:
        from hlq.calibrate import run_calibration
    except ImportError:
        print("calibrate 尚未实现（hlq/calibrate.py 不存在）")
        return 1
    return run_calibration(cfg, args) or 0


def cmd_set_abstraction(cfg: ConfigStore, args) -> int:
    acct = cfg.get_account(args.account)
    if acct is None:
        print(f"账户 {args.account} 不存在")
        return 2
    print(f"账户 {acct.name}（{acct.account_address}，网络 {acct.network}）将设置账户抽象模式为 {args.mode}")
    if not args.yes:
        print("这是链上账户设置变更，请确认后加 --yes 再执行")
        return 1
    from eth_account import Account
    from hyperliquid.exchange import Exchange
    key = acct.load_secret()
    wallet = Account.from_key(key)
    base = acct.api_url or cfg.api_url(acct.network)
    ex = Exchange(wallet, base, vault_address=acct.vault_address, account_address=acct.account_address)
    if wallet.address.lower() == acct.account_address.lower():
        res = ex.user_set_abstraction(acct.account_address, args.mode)
        how = "主钱包签名 userSetAbstraction"
    else:
        wire = {"unifiedAccount": "u", "portfolioMargin": "p", "disabled": "i"}[args.mode]
        res = ex.agent_set_abstraction(wire)
        how = "API 钱包签名 agentSetAbstraction"
    print(f"已提交（{how}）：")
    _pp(res)
    try:
        print("当前状态：", ex.info.query_user_abstraction_state(acct.account_address))
    except Exception as e:  # noqa: BLE001
        print(f"查询状态失败: {e}")
    return 0 if isinstance(res, dict) and res.get("status") == "ok" else 1


# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Hyperliquid HIP-3 美股永续 多账户程序化交易")
    p.add_argument("--log-level", default="INFO", help="日志级别（默认 INFO）")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="命令")

    s = sub.add_parser("universe", help="打印美股成交量 TOP N 与品种池状态")
    s.add_argument("--top", type=int, help="显示/入池数量（默认 settings.universe.top_n）")
    s.add_argument("--evaluate", action="store_true", help="强制评估并持久化品种池（引擎未运行时）")

    s = sub.add_parser("collect", help="采集 K 线入库（突破 5000 根限制需持续运行 --loop）")
    s.add_argument("--intervals", default="1d,1h,5m,1m", help="周期，逗号分隔")
    s.add_argument("--coins", default="universe", help="品种列表（逗号分隔）或 universe")
    s.add_argument("--loop", action="store_true", help="持续采集")
    s.add_argument("--every", type=float, default=600, help="--loop 时每轮间隔秒数（默认 600）")

    s = sub.add_parser("backtest", help="回测（调用 backtest.run_suite）")
    s.add_argument("--strategy", required=True, help="策略名，逗号分隔（strategies.yaml 中的名字）")
    s.add_argument("--coins", default="universe", help="品种列表（如 xyz:NVDA,xyz:TSLA）或 universe")
    s.add_argument("--intervals", help="周期覆盖，逗号分隔（默认用策略配置的周期，可写 config）")
    s.add_argument("--days", type=float, default=30, help="回测天数")
    s.add_argument("--capital", type=float, help="初始资金（默认取账户风控配置）")
    s.add_argument("--account", help="使用指定账户的风控参数")

    s = sub.add_parser("run", help="启动引擎 + 实时行情 + 控制 API")
    s.add_argument("--no-api", action="store_true", help="不启动控制 API")

    s = sub.add_parser("trade", help="手动开仓（引擎运行时经控制 API，否则本地执行）")
    s.add_argument("--account", required=True)
    s.add_argument("--coin", required=True, help="如 xyz:NVDA")
    s.add_argument("--side", required=True, choices=["long", "short"])
    s.add_argument("--usd", type=float, help="名义金额 USD")
    s.add_argument("--risk-pct", type=float, help="或：按权益百分比风险计算仓位")
    s.add_argument("--sl-pct", type=float, help="止损百分比")
    s.add_argument("--tp-pct", type=float, help="止盈百分比")
    s.add_argument("--sl", type=float, help="止损价格")
    s.add_argument("--tp", type=float, help="止盈价格")
    s.add_argument("--leverage", type=int, help="杠杆（受账户/品种上限约束）")
    s.add_argument("--trail-pct", type=float, help="移动止损距离百分比（浮盈 1R 后启用）")
    s.add_argument("--force", action="store_true", help="忽略时段/品种池限制（KILL 与风控仍有效）")

    s = sub.add_parser("close", help="手动平仓")
    s.add_argument("--account", required=True)
    s.add_argument("--coin")
    s.add_argument("--all", action="store_true", help="平掉该账户全部仓位")

    sub.add_parser("status", help="查看引擎心跳状态（state/status.json）")
    sub.add_parser("accounts", help="列出账户及私钥是否已配置")
    s = sub.add_parser("kill", help="KILL 开关：停止所有账户开新仓")
    s.add_argument("--close", action="store_true", help="同时全部平仓（KILL_CLOSE）")
    sub.add_parser("unkill", help="解除 KILL")

    s = sub.add_parser("pnl", help="历史盈亏报告（账本 state/ledger/<账户>/）")
    s.add_argument("--account", help="账户名（默认全部账户）")
    s.add_argument("--days", type=float, help="只统计最近 N 天")
    s.add_argument("--sync", action="store_true", help="实盘账户先从交易所同步成交与资金费")

    s = sub.add_parser("calibrate", help="参数样本外校准 + 显著性检验（结果写入 config/calibrated/）")
    s.add_argument("--strategy", default="trend_structure", help="策略名，逗号分隔")
    s.add_argument("--coins", default="universe", help="品种列表（逗号分隔）或 universe")
    s.add_argument("--interval", help="周期（默认用策略配置）")
    s.add_argument("--days", type=float, default=400, help="数据天数")
    s.add_argument("--train-frac", dest="train_frac", type=float, default=0.6, help="样本内比例")
    s.add_argument("--account", help="使用哪个账户的风控参数（默认中性档）")
    s.add_argument("--workers", type=int, help="并行进程数")

    s = sub.add_parser("set-abstraction", help="设置账户抽象模式（HIP-3 抵押需要）")
    s.add_argument("--account", required=True)
    s.add_argument("--mode", required=True, choices=["unifiedAccount", "portfolioMargin", "disabled"])
    s.add_argument("--yes", action="store_true", help="确认执行")
    return p


COMMANDS = {
    "universe": cmd_universe, "collect": cmd_collect, "backtest": cmd_backtest, "run": cmd_run,
    "trade": cmd_trade, "close": cmd_close, "status": cmd_status, "accounts": cmd_accounts,
    "kill": cmd_kill, "unkill": cmd_unkill, "set-abstraction": cmd_set_abstraction,
    "pnl": cmd_pnl, "calibrate": cmd_calibrate,
}


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    try:
        cfg = ConfigStore()
    except Exception as e:  # noqa: BLE001
        print(f"配置加载失败：{e}")
        return 2
    from hlq import timeutil
    try:
        timeutil.configure(cfg.settings.get("display_timezone"))
    except Exception as e:  # noqa: BLE001
        print(f"display_timezone 无效：{e}")
    log_dir = Path((cfg.settings.get("engine", {}) or {}).get("log_dir", "logs"))
    setup_logging(log_dir if log_dir.is_absolute() else ROOT / log_dir, args.log_level)
    try:
        return COMMANDS[args.cmd](cfg, args) or 0
    except KeyboardInterrupt:
        print("已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
