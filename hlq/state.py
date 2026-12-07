"""账户本地状态持久化 + 重启对账 + 单实例锁。

- 每个账户一个 JSON：state/<account>.json（原子写：tmp + fsync + os.replace）。
- 交易记录追加写 state/trades_<account>.csv（TradeRecord 字段）。
- reconcile()：重启/断线恢复后，以交易所仓位为"真相"修正本地托管记录并补挂保护单。
- acquire_lock()：fcntl.flock 独占锁，防止同一账户被两个进程同时交易。
"""
from __future__ import annotations

import csv
import fcntl
import json
import logging
import os
import threading
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Callable

from .types import ExchangePosition, ManagedPosition, TradeRecord

log = logging.getLogger("hlq.state")

TRADE_FIELDS = [f.name for f in fields(TradeRecord)]


def atomic_write_json(path: str | Path, data) -> None:
    """原子写 JSON：先写临时文件并 fsync，再 os.replace 覆盖，最后 fsync 目录。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    try:
        dfd = os.open(str(p.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:  # 部分文件系统不支持目录 fsync
        pass


def now_ms() -> int:
    return int(time.time() * 1000)


class AccountState:
    """单个账户的本地状态（托管仓位、配对、日内起始权益、halt、错误计数）。"""

    VERSION = 1

    def __init__(self, account: str, state_dir: str | Path = "state", autoload: bool = True):
        self.account = account
        self.dir = Path(state_dir)
        self.path = self.dir / f"{account}.json"
        self.trades_path = self.dir / f"trades_{account}.csv"
        self.lock = threading.RLock()
        self.positions: dict[str, ManagedPosition] = {}
        self.pairs: dict[str, dict] = {}
        self.day: str | None = None               # UTC 日期 YYYY-MM-DD
        self.day_start_equity: float | None = None
        self.halted: bool = False
        self.halt_reason: str | None = None
        self.error_count: int = 0                 # 连续下单错误次数
        self.paused_until_ms: int = 0             # 因连续错误暂停到何时
        self.extra: dict = {}
        if autoload:
            self.load()

    # ---------- 持久化 ----------
    def to_dict(self) -> dict:
        with self.lock:
            return {
                "version": self.VERSION,
                "account": self.account,
                "saved_ms": now_ms(),
                "positions": {k: v.to_dict() for k, v in self.positions.items()},
                "pairs": self.pairs,
                "day": self.day,
                "day_start_equity": self.day_start_equity,
                "halted": self.halted,
                "halt_reason": self.halt_reason,
                "error_count": self.error_count,
                "paused_until_ms": self.paused_until_ms,
                "extra": self.extra,
            }

    def load(self) -> bool:
        """从磁盘恢复；文件不存在返回 False。文件损坏时备份后从空状态开始（并记录错误）。"""
        if not self.path.exists():
            return False
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            bak = self.path.with_name(self.path.name + f".corrupt{int(time.time())}")
            log.error("账户 %s 状态文件损坏(%s)，已备份到 %s，从空状态开始（将通过对账恢复）", self.account, e, bak)
            try:
                os.replace(self.path, bak)
            except OSError:
                pass
            return False
        with self.lock:
            self.positions = {k: ManagedPosition.from_dict(v) for k, v in (d.get("positions") or {}).items()}
            self.pairs = dict(d.get("pairs") or {})
            self.day = d.get("day")
            self.day_start_equity = d.get("day_start_equity")
            self.halted = bool(d.get("halted", False))
            self.halt_reason = d.get("halt_reason")
            self.error_count = int(d.get("error_count", 0))
            self.paused_until_ms = int(d.get("paused_until_ms", 0))
            self.extra = dict(d.get("extra") or {})
        return True

    def save(self) -> None:
        atomic_write_json(self.path, self.to_dict())

    # ---------- 托管仓位 ----------
    def add_position(self, mp: ManagedPosition, save: bool = True) -> None:
        with self.lock:
            self.positions[mp.coin] = mp
        if save:
            self.save()

    def remove_position(self, coin: str, save: bool = True) -> ManagedPosition | None:
        with self.lock:
            mp = self.positions.pop(coin, None)
        if save:
            self.save()
        return mp

    def get_position(self, coin: str) -> ManagedPosition | None:
        with self.lock:
            return self.positions.get(coin)

    # ---------- 配对（跨 DEX 套利） ----------
    def add_pair(self, pair_id: str, info: dict, save: bool = True) -> None:
        with self.lock:
            self.pairs[pair_id] = dict(info)
        if save:
            self.save()

    def remove_pair(self, pair_id: str, save: bool = True) -> dict | None:
        with self.lock:
            p = self.pairs.pop(pair_id, None)
        if save:
            self.save()
        return p

    # ---------- halt / 暂停 ----------
    def halt(self, reason: str, save: bool = True) -> None:
        with self.lock:
            if not self.halted or self.halt_reason != reason:
                log.warning("账户 %s 停止开新仓：%s", self.account, reason)
            self.halted = True
            self.halt_reason = reason
        if save:
            self.save()

    def resume(self, save: bool = True) -> None:
        with self.lock:
            if self.halted:
                log.info("账户 %s 解除停止开仓（原因：%s）", self.account, self.halt_reason)
            self.halted = False
            self.halt_reason = None
            self.error_count = 0
            self.paused_until_ms = 0
        if save:
            self.save()

    # ---------- 交易记录 ----------
    def record_trade(self, tr: TradeRecord) -> None:
        """追加一行到 trades_<account>.csv（首次写入带表头）。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        new = not self.trades_path.exists() or self.trades_path.stat().st_size == 0
        with self.lock, open(self.trades_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
            if new:
                w.writeheader()
            w.writerow(asdict(tr))
            f.flush()
            os.fsync(f.fileno())

    def read_trades(self, limit: int | None = None) -> list[dict]:
        if not self.trades_path.exists():
            return []
        with open(self.trades_path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        return rows[-limit:] if limit else rows


# ---------------------------------------------------------------------------
# 对账
# ---------------------------------------------------------------------------

def is_sl_order(o: dict, is_long: bool, ref_px: float | None) -> bool:
    """判断一张挂单是否为覆盖该方向仓位的止损触发单。"""
    if not o.get("isTrigger") or not o.get("reduceOnly", True):
        return False
    closing_buy = not is_long
    if bool(o.get("is_buy", o.get("side") == "B")) != closing_buy:
        return False
    ot = str(o.get("orderType", ""))
    if "Stop" in ot:
        return True
    if "Take Profit" in ot:
        return False
    tp = float(o.get("triggerPx") or 0)
    if ref_px and tp > 0:
        return tp < ref_px if is_long else tp > ref_px
    return False


def is_tp_order(o: dict, is_long: bool) -> bool:
    if not o.get("isTrigger"):
        return False
    closing_buy = not is_long
    if bool(o.get("is_buy", o.get("side") == "B")) != closing_buy:
        return False
    return "Take Profit" in str(o.get("orderType", ""))


def reconcile(state: AccountState, exchange_positions: dict[str, ExchangePosition], open_orders: list[dict],
              executor, default_sl_pct: float = 3.0, price_fn: Callable[[str], float] | None = None,
              close_on_protect_fail: bool = True, strategy_for_orphan: str = "orphan") -> list[str]:
    """重启/断线恢复后对账，返回中文事件描述列表。

    规则：
    1. 交易所有仓、本地无记录（孤儿仓位）→ 生成托管记录（strategy=orphan）；若已有止损单则沿用其触发价，
       否则按 default_sl_pct% 止损（相对入场价；若当前价已越过该止损，则相对当前价）并补挂保护单。
    2. 本地有记录、交易所已无仓 → 视为已被 TP/SL/强平，写入交易记录（出场价为估算）并移除。
    3. 数量/方向不一致 → 以交易所为准更新本地记录，并调用 ensure_protection 调整保护单数量。
    4. 所有仍持有的仓位都调用 ensure_protection 确认有止损；补挂失败且 close_on_protect_fail → 市价平仓。
    5. 无仓位品种上残留的 reduceOnly 触发单 → 撤销。
    """
    events: list[str] = []
    ts = now_ms()

    def px_of(coin: str, fallback: float) -> float:
        if price_fn:
            try:
                p = float(price_fn(coin))
                if p > 0:
                    return p
            except Exception:  # noqa: BLE001
                pass
        return fallback

    orders_by_coin: dict[str, list[dict]] = {}
    for o in open_orders or []:
        orders_by_coin.setdefault(o.get("coin", ""), []).append(o)

    with state.lock:
        local = dict(state.positions)

    # 2. 本地有、交易所无
    for coin, mp in local.items():
        ep = exchange_positions.get(coin)
        if ep is not None and abs(ep.szi) > 0:
            continue
        exit_px = px_of(coin, mp.sl or mp.entry_px)
        sign = 1 if mp.is_long else -1
        pnl = (exit_px - mp.entry_px) * mp.size * sign
        state.record_trade(TradeRecord(
            account=state.account, strategy=mp.strategy, coin=coin, side=mp.side, size=mp.size,
            entry_px=mp.entry_px, exit_px=exit_px, opened_ms=mp.opened_ms, closed_ms=ts,
            pnl=round(pnl, 6), fees=0.0, reason="对账：交易所已无仓位（可能已触发止盈/止损或被强平，出场价为估算）",
            pair_id=mp.pair_id,
        ))
        state.remove_position(coin, save=False)
        events.append(f"{coin}: 本地记录的{'多' if mp.is_long else '空'}仓 {mp.size} 在交易所已不存在，"
                      f"已记录平仓（估算出场价 {exit_px}，估算盈亏 {pnl:.2f}）并移除")

    # 1 / 3 / 4. 交易所有仓
    for coin, ep in exchange_positions.items():
        if abs(ep.szi) <= 0:
            continue
        is_long = ep.szi > 0
        size = abs(ep.szi)
        cur_px = px_of(coin, ep.entry_px)
        mp = state.get_position(coin)
        coin_orders = orders_by_coin.get(coin, [])
        if mp is not None and mp.is_long != is_long:
            events.append(f"{coin}: 本地记录方向与交易所相反，按孤儿仓位重新托管")
            state.remove_position(coin, save=False)
            mp = None
        if mp is None:
            sls = [o for o in coin_orders if is_sl_order(o, is_long, cur_px)]
            tps = [o for o in coin_orders if is_tp_order(o, is_long)]
            if sls:
                best = max(sls, key=lambda o: float(o.get("sz") or 0))
                sl = float(best["triggerPx"])
                sl_oid = best.get("oid")
            else:
                f = default_sl_pct / 100.0
                base = ep.entry_px
                sl = base * (1 - f) if is_long else base * (1 + f)
                if (is_long and sl >= cur_px) or ((not is_long) and sl <= cur_px):
                    sl = cur_px * (1 - f) if is_long else cur_px * (1 + f)
                sl_oid = None
            tp = float(tps[0]["triggerPx"]) if tps else None
            mp = ManagedPosition(
                coin=coin, side="long" if is_long else "short", size=size, entry_px=ep.entry_px,
                sl=sl, tp=tp, strategy=strategy_for_orphan, opened_ms=ts, best_px=ep.entry_px,
                initial_risk=abs(ep.entry_px - sl), sl_oid=sl_oid, tp_oid=tps[0].get("oid") if tps else None,
                leverage=ep.leverage, meta={"orphan": True},
            )
            state.add_position(mp, save=False)
            events.append(f"{coin}: 发现孤儿{'多' if is_long else '空'}仓 {size}（入场 {ep.entry_px}），已生成托管记录，"
                          f"止损 {sl:.6g}{'（沿用已有止损单）' if sl_oid else f'（默认 {default_sl_pct}%）'}")
        elif abs(mp.size - size) > 1e-9:
            events.append(f"{coin}: 数量不一致（本地 {mp.size}，交易所 {size}），以交易所为准并调整保护单")
            mp.size = size
            mp.entry_px = ep.entry_px or mp.entry_px

        # 确认保护单
        try:
            r = executor.ensure_protection(coin, is_long, size, mp.sl, mp.tp)
        except Exception as e:  # noqa: BLE001  ExecutorUnavailable 等
            events.append(f"{coin}: 检查保护单失败（{e}），稍后重试")
            continue
        if r.ok:
            if r.sl_oid:
                mp.sl_oid = r.sl_oid
            if r.tp_oid:
                mp.tp_oid = r.tp_oid
            if r.raw and isinstance(r.raw, dict) and r.raw.get("placed"):
                events.append(f"{coin}: 已补挂保护单 {r.raw.get('placed')}")
        else:
            events.append(f"{coin}: 补挂止损失败：{r.error}")
            if close_on_protect_fail:
                try:
                    cr = executor.close_position(coin, None, reason="对账补挂止损失败")
                    if cr.ok:
                        state.remove_position(coin, save=False)
                        events.append(f"{coin}: 无法补挂止损，已市价平仓（成交 {cr.filled_sz} @ {cr.avg_px}）")
                    else:
                        events.append(f"{coin}: 无法补挂止损且平仓失败：{cr.error}（需人工处理！）")
                except Exception as e:  # noqa: BLE001
                    events.append(f"{coin}: 无法补挂止损且平仓异常：{e}（需人工处理！）")

    # 5. 无仓位品种上的残留触发单
    for coin, olist in orders_by_coin.items():
        ep = exchange_positions.get(coin)
        if ep is not None and abs(ep.szi) > 0:
            continue
        stale = [o for o in olist if o.get("isTrigger") and o.get("reduceOnly", False)]
        if stale:
            try:
                executor.cancel_all(coin)
                events.append(f"{coin}: 无仓位但残留 {len(stale)} 张触发单，已撤销")
            except Exception as e:  # noqa: BLE001
                events.append(f"{coin}: 撤销残留触发单失败：{e}")

    state.save()
    for e in events:
        log.info("[对账 %s] %s", state.account, e)
    return events


# ---------------------------------------------------------------------------
# 单实例锁
# ---------------------------------------------------------------------------

class LockHeld(RuntimeError):
    """锁已被其他进程持有。"""


def acquire_lock(path: str | Path):
    """获取独占文件锁（非阻塞）。成功返回打开的文件对象（需保持引用，进程退出自动释放）；
    已被其他进程持有则抛 LockHeld。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        holder = f.read().strip()
        f.close()
        raise LockHeld(f"锁文件 {p} 已被其他进程持有（{holder or '未知 pid'}），同一账户不能被两个进程同时交易")
    f.seek(0)
    f.truncate()
    f.write(f"pid={os.getpid()} ts={int(time.time())}\n")
    f.flush()
    return f


def release_lock(f) -> None:
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()
