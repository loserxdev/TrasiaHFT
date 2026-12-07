"""历史盈亏详细账本（每个账户独立）。

目录 state/ledger/<账户>/
  events.jsonl   全量事件流水（追加写，永不改写）：开仓 / 平仓 / 部分平仓 / 止损移动 / 止盈止损触发 /
                 资金费 / 拒单 / 风控暂停 / 对账修正 / 交易所成交同步 等，每条带 UTC 与纽约时间
  open.json      当前未平仓交易的明细（含实时 MAE / MFE），原子写，重启可恢复
  trades.csv     每笔已平仓交易一行（字段见 TRADE_FIELDS）
  daily.csv      日度汇总（按纽约交易日），每次平仓后重算
  fills.jsonl    实盘：从交易所同步的逐笔成交（userFillsByTime，含交易所 closedPnl / fee）
  funding.jsonl  实盘：从交易所同步的资金费（userFunding）

所有金额单位 USD；时间以新加坡时间（UTC+8，可配置）为主显示，同时保留毫秒时间戳、UTC、纽约时间。
交易日（trading_day）按美股口径（纽约时间，夜盘 21:00 ET 后归属下一交易日）。
"""
from __future__ import annotations

import csv
import json
import logging
import os
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import sessions, timeutil

log = logging.getLogger("hlq.ledger")
NY = ZoneInfo("America/New_York")

TRADE_FIELDS = [
    "trade_id", "account", "strategy", "setup", "coin", "side", "size", "notional_usd", "leverage",
    "session_open", "trading_day", "opened_sgt", "closed_sgt", "opened_utc", "closed_utc",
    "opened_ny", "closed_ny", "hold_minutes",
    "ref_entry_px", "entry_px", "entry_slippage_bps", "initial_sl", "final_sl", "tp", "exit_px",
    "exit_slippage_bps", "exit_reason", "stop_moves",
    "gross_pnl", "entry_fee", "exit_fee", "funding", "net_pnl",
    "initial_risk_usd", "r_multiple", "return_on_equity_pct",
    "mae_pct", "mfe_pct", "mae_r", "mfe_r", "equity_before", "equity_after",
    "signal_reason", "regime", "cycle_pos", "obos_pct", "pair_id", "dry_run",
]
DAILY_FIELDS = ["trading_day", "trades", "wins", "losses", "win_rate_pct", "gross_pnl", "fees", "funding",
                "net_pnl", "avg_r", "best_trade", "worst_trade", "cum_net_pnl", "equity_end"]


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="seconds")


def _ny(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=NY).strftime("%Y-%m-%d %H:%M:%S")


def _sgt(ms: int) -> str:
    """显示时区（默认新加坡 UTC+8）。"""
    return timeutil.fmt(ms)


def _now() -> int:
    return int(time.time() * 1000)


@dataclass
class OpenTrade:
    trade_id: str
    coin: str
    side: str
    size: float
    entry_px: float
    ref_entry_px: float
    initial_sl: float
    sl: float
    tp: float | None
    strategy: str
    opened_ms: int
    leverage: int | None = None
    entry_fee: float = 0.0
    funding: float = 0.0
    equity_before: float = 0.0
    best_px: float | None = None
    worst_px: float | None = None
    stop_moves: int = 0
    realized_partial: float = 0.0      # 部分平仓已实现的净盈亏
    fees_partial: float = 0.0
    signal_reason: str = ""
    meta: dict = field(default_factory=dict)
    pair_id: str | None = None
    orig_size: float = 0.0             # 开仓时的原始数量（R 倍数、名义金额按此计算）

    @property
    def sgn(self) -> int:
        return 1 if self.side == "long" else -1


class Ledger:
    def __init__(self, account: str, state_dir: str | Path = "state", dry_run: bool = True):
        self.account = account
        self.dry_run = dry_run
        self.dir = Path(state_dir) / "ledger" / account
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.open: dict[str, OpenTrade] = {}
        self._dirty_excursion = False
        self._load_open()

    # ------------------------------------------------------------ 基础写入
    def event(self, etype: str, **payload) -> None:
        """追加一条事件流水（中文 type + 结构化字段）。写失败只记日志，不影响交易。"""
        ts = payload.pop("ts", None) or _now()
        rec = {"ts": ts, "sgt": _sgt(ts), "utc": _iso(ts), "ny": _ny(ts), "session": sessions.session_at(ts),
               "account": self.account, "type": etype, **payload}
        try:
            with self.lock, open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError as e:
            log.error("[%s] 写入事件流水失败: %s", self.account, e)

    def _save_open(self) -> None:
        try:
            tmp = self.dir / "open.json.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({k: asdict(v) for k, v in self.open.items()}, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.dir / "open.json")
        except OSError as e:
            log.error("[%s] 保存未平仓明细失败: %s", self.account, e)

    def _load_open(self) -> None:
        p = self.dir / "open.json"
        if not p.exists():
            return
        try:
            d = json.loads(p.read_text())
            self.open = {k: OpenTrade(**v) for k, v in d.items()}
        except (OSError, ValueError, TypeError) as e:
            log.error("[%s] 未平仓明细文件损坏（已忽略，等待对账重建）: %s", self.account, e)

    # ------------------------------------------------------------ 交易生命周期
    def record_open(self, coin: str, side: str, size: float, entry_px: float, sl: float, tp: float | None,
                    strategy: str, *, ref_px: float | None = None, fee: float = 0.0, leverage: int | None = None,
                    equity_before: float = 0.0, signal_reason: str = "", meta: dict | None = None,
                    pair_id: str | None = None, ts: int | None = None) -> str:
        ts = ts or _now()
        tid = f"{self.account}-{coin.replace(':', '_')}-{ts}-{uuid.uuid4().hex[:6]}"
        ot = OpenTrade(tid, coin, side, size, entry_px, ref_px or entry_px, sl, sl, tp, strategy, ts,
                       leverage, fee, 0.0, equity_before, entry_px, entry_px, 0, 0.0, 0.0,
                       signal_reason, dict(meta or {}), pair_id, size)
        with self.lock:
            self.open[coin] = ot
            self._save_open()
        slip = (entry_px / ot.ref_entry_px - 1) * 1e4 * ot.sgn if ot.ref_entry_px else 0
        self.event("开仓", ts=ts, trade_id=tid, coin=coin, side=side, size=size, entry_px=entry_px,
                   ref_px=ot.ref_entry_px, slippage_bps=round(slip, 2), sl=sl, tp=tp, fee=fee,
                   leverage=leverage, notional=round(size * entry_px, 2), strategy=strategy,
                   equity_before=equity_before, reason=signal_reason, meta=meta, pair_id=pair_id)
        log.info("[%s] 📒 开仓 %s %s %.6g @ %.6g（止损 %.6g 止盈 %s）%s", self.account, coin,
                 "多" if side == "long" else "空", size, entry_px, sl, tp, signal_reason)
        return tid

    def on_price(self, coin: str, px: float) -> None:
        """实时价格更新 MAE / MFE（内存更新，定期由 flush_excursions 落盘）。"""
        ot = self.open.get(coin)
        if not ot or px <= 0:
            return
        if ot.side == "long":
            ot.best_px = max(ot.best_px or px, px)
            ot.worst_px = min(ot.worst_px or px, px)
        else:
            ot.best_px = min(ot.best_px or px, px)
            ot.worst_px = max(ot.worst_px or px, px)
        self._dirty_excursion = True

    def flush_excursions(self) -> None:
        if self._dirty_excursion:
            with self.lock:
                self._save_open()
            self._dirty_excursion = False

    def record_stop_move(self, coin: str, new_sl: float, reason: str = "") -> None:
        ot = self.open.get(coin)
        if not ot:
            return
        old = ot.sl
        ot.sl = new_sl
        ot.stop_moves += 1
        with self.lock:
            self._save_open()
        self.event("止损移动", trade_id=ot.trade_id, coin=coin, old_sl=old, new_sl=new_sl, reason=reason)
        log.info("[%s] 📒 %s 止损 %.6g → %.6g（%s）", self.account, coin, old, new_sl, reason)

    def record_funding(self, coin: str, amount: float, rate: float | None = None, ts: int | None = None) -> None:
        """资金费：amount 为账户实际收到(+)/支付(-)的 USD。"""
        ot = self.open.get(coin)
        if ot:
            ot.funding += amount
            with self.lock:
                self._save_open()
        self.event("资金费", ts=ts, coin=coin, amount=amount, rate=rate,
                   trade_id=ot.trade_id if ot else None)

    def record_close(self, coin: str, exit_px: float, size: float | None, reason: str, *,
                     fee: float = 0.0, ref_px: float | None = None, equity_after: float | None = None,
                     ts: int | None = None) -> dict | None:
        """平仓（size 为 None 或 >= 持仓量视为全平，否则部分平仓）。返回该笔交易明细 dict（全平时）。"""
        ts = ts or _now()
        ot = self.open.get(coin)
        if not ot:
            self.event("平仓(无开仓记录)", ts=ts, coin=coin, exit_px=exit_px, size=size, reason=reason, fee=fee)
            log.warning("[%s] 平仓 %s 但账本无开仓记录（可能是重启前的仓位），已记录事件", self.account, coin)
            return None
        sz = ot.size if size is None or size >= ot.size * 0.999 else size
        gross = (exit_px - ot.entry_px) * sz * ot.sgn
        entry_fee_part = ot.entry_fee * (sz / ot.size) if ot.size else 0.0
        if sz < ot.size * 0.999:  # 部分平仓
            net = gross - fee - entry_fee_part
            ot.realized_partial += net
            ot.fees_partial += fee + entry_fee_part
            ot.entry_fee -= entry_fee_part
            ot.size -= sz
            with self.lock:
                self._save_open()
            self.event("部分平仓", ts=ts, trade_id=ot.trade_id, coin=coin, size=sz, remaining=ot.size,
                       exit_px=exit_px, gross_pnl=round(gross, 4), fee=fee, net_pnl=round(net, 4), reason=reason)
            log.info("[%s] 📒 部分平仓 %s %.6g @ %.6g 净盈亏 %+.2f（%s）", self.account, coin, sz, exit_px, net, reason)
            return None

        exit_fee = fee
        funding = ot.funding
        net = gross - exit_fee - ot.entry_fee + funding + ot.realized_partial
        total_size = ot.orig_size or sz   # 原始开仓数量
        init_risk_usd = abs(ot.entry_px - ot.initial_sl) * total_size
        best = ot.best_px or ot.entry_px
        worst = ot.worst_px or ot.entry_px
        mfe = (best - ot.entry_px) * ot.sgn / ot.entry_px * 100
        mae = (worst - ot.entry_px) * ot.sgn / ot.entry_px * 100
        risk_frac = abs(ot.entry_px - ot.initial_sl) / ot.entry_px * 100 if ot.entry_px else 0
        rec = {
            "trade_id": ot.trade_id, "account": self.account, "strategy": ot.strategy,
            "setup": ot.meta.get("setup", ""), "coin": coin, "side": ot.side, "size": round(total_size, 8),
            "notional_usd": round(total_size * ot.entry_px, 2), "leverage": ot.leverage,
            "session_open": sessions.session_at(ot.opened_ms), "trading_day": sessions.trading_day(ts),
            "opened_sgt": _sgt(ot.opened_ms), "closed_sgt": _sgt(ts),
            "opened_utc": _iso(ot.opened_ms), "opened_ny": _ny(ot.opened_ms),
            "closed_utc": _iso(ts), "closed_ny": _ny(ts), "hold_minutes": round((ts - ot.opened_ms) / 60000, 1),
            "ref_entry_px": ot.ref_entry_px, "entry_px": ot.entry_px,
            "entry_slippage_bps": round((ot.entry_px / ot.ref_entry_px - 1) * 1e4 * ot.sgn, 2) if ot.ref_entry_px else 0,
            "initial_sl": ot.initial_sl, "final_sl": ot.sl, "tp": ot.tp, "exit_px": exit_px,
            "exit_slippage_bps": round((ref_px / exit_px - 1) * 1e4 * ot.sgn, 2) if ref_px and exit_px else 0,
            "exit_reason": reason, "stop_moves": ot.stop_moves,
            "gross_pnl": round(gross + ot.realized_partial + ot.fees_partial, 4),
            "entry_fee": round(ot.entry_fee + ot.fees_partial, 6), "exit_fee": round(exit_fee, 6),
            "funding": round(funding, 6), "net_pnl": round(net, 4),
            "initial_risk_usd": round(init_risk_usd, 4),
            "r_multiple": round(net / init_risk_usd, 3) if init_risk_usd > 0 else None,
            "return_on_equity_pct": round(net / ot.equity_before * 100, 4) if ot.equity_before else None,
            "mae_pct": round(mae, 3), "mfe_pct": round(mfe, 3),
            "mae_r": round(mae / risk_frac, 3) if risk_frac else None,
            "mfe_r": round(mfe / risk_frac, 3) if risk_frac else None,
            "equity_before": round(ot.equity_before, 2),
            "equity_after": round(equity_after, 2) if equity_after is not None else None,
            "signal_reason": ot.signal_reason, "regime": ot.meta.get("regime"),
            "cycle_pos": ot.meta.get("cycle_pos"), "obos_pct": ot.meta.get("obos_pct"),
            "pair_id": ot.pair_id, "dry_run": self.dry_run,
        }
        with self.lock:
            self.open.pop(coin, None)
            self._save_open()
            self._append_trade(rec)
            self._rebuild_daily()
        self.event("平仓", ts=ts, **{k: rec[k] for k in ("trade_id", "coin", "side", "size", "entry_px", "exit_px",
                                                          "exit_reason", "gross_pnl", "entry_fee", "exit_fee",
                                                          "funding", "net_pnl", "r_multiple", "hold_minutes",
                                                          "mae_pct", "mfe_pct")})
        log.info("[%s] 📒 平仓 %s %s @ %.6g → %.6g 净盈亏 %+.2f USD（%sR，手续费 %.2f，资金费 %+.2f，持仓 %.0f 分钟）原因：%s",
                 self.account, coin, "多" if ot.side == "long" else "空", ot.entry_px, exit_px, net,
                 rec["r_multiple"], rec["entry_fee"] + rec["exit_fee"], funding, rec["hold_minutes"], reason)
        return rec

    # ------------------------------------------------------------ 文件
    def _append_trade(self, rec: dict) -> None:
        p = self.dir / "trades.csv"
        new = not p.exists()
        try:
            with open(p, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
                w = csv.DictWriter(f, fieldnames=TRADE_FIELDS, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(rec)
        except OSError as e:
            log.error("[%s] 写入 trades.csv 失败: %s；明细：%s", self.account, e, rec)

    def trades(self, days: float | None = None) -> list[dict]:
        p = self.dir / "trades.csv"
        if not p.exists():
            return []
        with open(p, encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if days:
            cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
            rows = [r for r in rows if datetime.fromisoformat(r["closed_utc"]).timestamp() >= cutoff]
        for r in rows:
            for k in ("net_pnl", "gross_pnl", "entry_fee", "exit_fee", "funding", "hold_minutes", "notional_usd"):
                r[k] = float(r.get(k) or 0)
            r["r_multiple"] = float(r["r_multiple"]) if r.get("r_multiple") not in (None, "", "None") else None
        return rows

    def _rebuild_daily(self) -> None:
        rows = self.trades()
        by: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            by[r["trading_day"]].append(r)
        cum = 0.0
        out = []
        for day in sorted(by):
            ts = by[day]
            net = sum(t["net_pnl"] for t in ts)
            cum += net
            wins = sum(1 for t in ts if t["net_pnl"] > 0)
            rs = [t["r_multiple"] for t in ts if t["r_multiple"] is not None]
            eq_end = next((t.get("equity_after") for t in reversed(ts) if t.get("equity_after") not in (None, "", "None")), "")
            out.append({
                "trading_day": day, "trades": len(ts), "wins": wins, "losses": len(ts) - wins,
                "win_rate_pct": round(wins / len(ts) * 100, 1),
                "gross_pnl": round(sum(t["gross_pnl"] for t in ts), 2),
                "fees": round(sum(t["entry_fee"] + t["exit_fee"] for t in ts), 2),
                "funding": round(sum(t["funding"] for t in ts), 2), "net_pnl": round(net, 2),
                "avg_r": round(sum(rs) / len(rs), 3) if rs else "",
                "best_trade": round(max(t["net_pnl"] for t in ts), 2),
                "worst_trade": round(min(t["net_pnl"] for t in ts), 2),
                "cum_net_pnl": round(cum, 2), "equity_end": eq_end,
            })
        try:
            tmp = self.dir / "daily.csv.tmp"
            with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=DAILY_FIELDS)
                w.writeheader()
                w.writerows(out)
            os.replace(tmp, self.dir / "daily.csv")
        except OSError as e:
            log.error("[%s] 写入 daily.csv 失败: %s", self.account, e)

    # ------------------------------------------------------------ 报告
    def report(self, days: float | None = None) -> dict:
        rows = self.trades(days)
        def agg(key):
            g: dict[str, list[dict]] = defaultdict(list)
            for r in rows:
                g[r.get(key) or "-"].append(r)
            res = {}
            for k, ts in sorted(g.items(), key=lambda kv: -sum(t["net_pnl"] for t in kv[1])):
                wins = [t for t in ts if t["net_pnl"] > 0]
                losses = [t for t in ts if t["net_pnl"] <= 0]
                gp = sum(t["net_pnl"] for t in wins)
                gl = -sum(t["net_pnl"] for t in losses)
                rs = [t["r_multiple"] for t in ts if t["r_multiple"] is not None]
                res[k] = {"笔数": len(ts), "胜率%": round(len(wins) / len(ts) * 100, 1),
                          "净盈亏": round(sum(t["net_pnl"] for t in ts), 2),
                          "手续费": round(sum(t["entry_fee"] + t["exit_fee"] for t in ts), 2),
                          "资金费": round(sum(t["funding"] for t in ts), 2),
                          "平均R": round(sum(rs) / len(rs), 2) if rs else None,
                          "盈亏比": round((gp / len(wins)) / (gl / len(losses)), 2) if wins and losses and gl else None,
                          "利润因子": round(gp / gl, 2) if gl else None,
                          "平均持仓分钟": round(sum(t["hold_minutes"] for t in ts) / len(ts), 1)}
            return res
        # 最大回撤（按平仓顺序累计净值）
        cum = peak = mdd = 0.0
        for r in sorted(rows, key=lambda x: x["closed_utc"]):
            cum += r["net_pnl"]
            peak = max(peak, cum)
            mdd = max(mdd, peak - cum)
        total = agg("account").get(self.account, {})
        return {"账户": self.account, "区间天数": days or "全部", "总计": total, "最大回撤USD": round(mdd, 2),
                "按日": agg("trading_day"), "按策略": agg("strategy"), "按品种": agg("coin"),
                "按开仓时段": agg("session_open"), "按入场类型": agg("setup"), "按方向": agg("side"),
                "按离场原因": agg("exit_reason"), "未平仓": {k: asdict(v) for k, v in self.open.items()}}

    def print_report(self, days: float | None = None) -> None:
        rep = self.report(days)
        print(f"\n════════ 盈亏报告：{self.account}（{'近 %s 天' % days if days else '全部历史'}）════════")
        t = rep["总计"]
        if not t:
            print("  暂无已平仓交易")
        else:
            print(f"  总笔数 {t['笔数']}  胜率 {t['胜率%']}%  净盈亏 {t['净盈亏']:+.2f} USD  手续费 {t['手续费']:.2f}"
                  f"  资金费 {t['资金费']:+.2f}  平均R {t['平均R']}  利润因子 {t['利润因子']}  最大回撤 {rep['最大回撤USD']:.2f}")
            for sec in ("按策略", "按品种", "按开仓时段", "按入场类型", "按方向", "按离场原因"):
                print(f"\n  ── {sec} ──")
                print(f"  {'分组':<22}{'笔数':>6}{'胜率%':>8}{'净盈亏':>12}{'手续费':>10}{'平均R':>8}{'利润因子':>10}")
                for k, v in rep[sec].items():
                    print(f"  {str(k):<22}{v['笔数']:>6}{v['胜率%']:>8}{v['净盈亏']:>12.2f}{v['手续费']:>10.2f}"
                          f"{str(v['平均R']):>8}{str(v['利润因子']):>10}")
            print("\n  ── 最近 10 个交易日 ──")
            for d, v in list(sorted(rep["按日"].items()))[-10:]:
                print(f"  {d}  笔数 {v['笔数']:>3}  净盈亏 {v['净盈亏']:>+10.2f}  胜率 {v['胜率%']}%")
        if rep["未平仓"]:
            print("\n  ── 未平仓 ──")
            for c, o in rep["未平仓"].items():
                print(f"  {c} {'多' if o['side'] == 'long' else '空'} {o['size']} @ {o['entry_px']}  止损 {o['sl']}"
                      f"  开仓 {_sgt(o['opened_ms'])} SGT  策略 {o['strategy']}")
        print(f"\n  明细文件：{self.dir}/trades.csv、daily.csv、events.jsonl")

    # ------------------------------------------------------------ 实盘同步
    def sync_from_exchange(self, info_post, user: str, lookback_days: float = 30) -> dict:
        """从交易所拉取成交与资金费，增量写入 fills.jsonl / funding.jsonl，返回交易所口径统计。
        info_post: callable(body) -> json（例如 InfoClient.post）。只读，不签名。"""
        state_p = self.dir / "sync_state.json"
        st = json.loads(state_p.read_text()) if state_p.exists() else {}
        start = int(st.get("last_fill_ms", _now() - lookback_days * 86400_000)) + 1
        fstart = int(st.get("last_funding_ms", _now() - lookback_days * 86400_000)) + 1
        n_fill = n_fund = 0
        closed_pnl = fees = funding = 0.0
        # 成交（分页：每次最多 2000 条，按时间推进）
        while True:
            fills = info_post({"type": "userFillsByTime", "user": user, "startTime": start,
                               "aggregateByTime": False}) or []
            if not fills:
                break
            with open(self.dir / "fills.jsonl", "a", encoding="utf-8") as f:
                for x in fills:
                    f.write(json.dumps(x, ensure_ascii=False) + "\n")
                    closed_pnl += float(x.get("closedPnl") or 0)
                    fees += float(x.get("fee") or 0)
            n_fill += len(fills)
            start = max(int(x["time"]) for x in fills) + 1
            st["last_fill_ms"] = start - 1
            if len(fills) < 2000:
                break
        while True:
            fund = info_post({"type": "userFunding", "user": user, "startTime": fstart}) or []
            if not fund:
                break
            with open(self.dir / "funding.jsonl", "a", encoding="utf-8") as f:
                for x in fund:
                    f.write(json.dumps(x, ensure_ascii=False) + "\n")
                    usdc = float((x.get("delta") or {}).get("usdc") or 0)
                    funding += usdc
            n_fund += len(fund)
            fstart = max(int(x["time"]) for x in fund) + 1
            st["last_funding_ms"] = fstart - 1
            if len(fund) < 500:
                break
        state_p.write_text(json.dumps(st))
        res = {"新增成交": n_fill, "新增资金费记录": n_fund, "交易所已实现盈亏": round(closed_pnl, 4),
               "手续费": round(fees, 4), "资金费": round(funding, 4),
               "净额": round(closed_pnl - fees + funding, 4)}
        self.event("交易所同步", **res)
        log.info("[%s] 交易所同步完成：%s", self.account, res)
        return res
