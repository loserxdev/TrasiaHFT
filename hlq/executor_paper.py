"""模拟盘执行器：用实时价格撮合，维护现金/仓位/TP-SL 触发单，状态原子写入 state/paper_<name>.json。

撮合规则：
- 市价入场/平仓：成交价 = 当前价 ± slippage_bps × 时段系数（非 regular 时段滑点放大），扣 taker_fee_bps。
- TP/SL 为"市价触发单"：on_price 中价格触及触发价即按"当前价"成交（跳空时按跳空后的当前价成交，
  不按触发价），再叠加滑点与手续费。
- 每个品种只允许一个方向的仓位（与交易所单向持仓一致）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from . import sessions
from .executor_base import BaseExecutor
from .market import MarketData
from .rounding import round_sz
from .state import atomic_write_json
from .types import ExchangePosition, OrderResult

log = logging.getLogger("hlq.paper")

MIN_NOTIONAL_USD = 10.0
DEFAULT_SESSION_SLIPPAGE_MULT = {"regular": 1.0, "pre": 2.0, "post": 2.0, "overnight": 3.0,
                                 "break": 4.0, "closed": 4.0}


class PaperExecutor(BaseExecutor):
    def __init__(self, name: str, market: MarketData, costs: dict, capital: float, state_dir: str | Path = "state"):
        self.name = name
        self.dry_run = True
        self.market = market
        self.costs = dict(costs or {})
        self.capital = float(capital)
        self.path = Path(state_dir) / f"paper_{name}.json"
        self.lock = threading.RLock()
        self.cash = float(capital)                 # 已实现余额（含已扣手续费）
        self.pos: dict[str, dict] = {}             # coin -> {side,size,entry_px,leverage,opened_ms,fees}
        self.orders: dict[int, dict] = {}          # oid -> {coin,tpsl,triggerPx,sz,is_buy}
        self.next_oid = 1
        self.realized = 0.0
        self.fees_paid = 0.0
        self.last_px: dict[str, float] = {}
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("模拟盘 %s 状态文件读取失败(%s)，使用初始资金 %.2f", self.name, e, self.capital)
            return
        self.cash = float(d.get("cash", self.capital))
        self.pos = dict(d.get("positions") or {})
        self.orders = {int(k): v for k, v in (d.get("orders") or {}).items()}
        self.next_oid = int(d.get("next_oid", 1))
        self.realized = float(d.get("realized", 0.0))
        self.fees_paid = float(d.get("fees_paid", 0.0))
        self.last_px = {k: float(v) for k, v in (d.get("last_px") or {}).items()}
        log.info("模拟盘 %s 已恢复：现金 %.2f，持仓 %d，挂单 %d", self.name, self.cash, len(self.pos), len(self.orders))

    def _save(self) -> None:
        atomic_write_json(self.path, {
            "name": self.name, "capital": self.capital, "cash": self.cash, "positions": self.pos,
            "orders": {str(k): v for k, v in self.orders.items()}, "next_oid": self.next_oid,
            "realized": self.realized, "fees_paid": self.fees_paid, "last_px": self.last_px,
            "saved_ms": int(time.time() * 1000),
        })

    # ---------- 工具 ----------
    def _px(self, coin: str) -> float:
        try:
            p = float(self.market.price(coin))
            if p > 0:
                return p
        except Exception:  # noqa: BLE001
            pass
        p = self.last_px.get(coin)
        if not p:
            raise RuntimeError(f"{coin} 没有可用价格")
        return p

    def _slip(self, ts_ms: int | None = None) -> float:
        bps = float(self.costs.get("slippage_bps", 3))
        mult_map = {**DEFAULT_SESSION_SLIPPAGE_MULT, **(self.costs.get("session_slippage_mult") or {})}
        try:
            sess = sessions.session_at(ts_ms if ts_ms is not None else int(time.time() * 1000))
        except Exception:  # noqa: BLE001
            sess = "regular"
        return bps * float(mult_map.get(sess, 1.0)) / 1e4

    def _fee(self, notional: float) -> float:
        return abs(notional) * float(self.costs.get("taker_fee_bps", 4.5)) / 1e4

    def _sz_dec(self, coin: str) -> int:
        try:
            return self.market.asset(coin).sz_decimals
        except Exception:  # noqa: BLE001
            return 6

    def _new_oid(self) -> int:
        oid = self.next_oid
        self.next_oid += 1
        return oid

    def _add_trigger(self, coin: str, tpsl: str, px: float, sz: float, is_buy: bool) -> int:
        oid = self._new_oid()
        self.orders[oid] = {"coin": coin, "tpsl": tpsl, "triggerPx": float(px), "sz": float(sz), "is_buy": is_buy}
        return oid

    def _cancel_coin_triggers(self, coin: str, tpsl: str | None = None) -> None:
        for oid in [k for k, v in self.orders.items() if v["coin"] == coin and (tpsl is None or v["tpsl"] == tpsl)]:
            self.orders.pop(oid, None)

    def _unrealized(self) -> float:
        u = 0.0
        for coin, p in self.pos.items():
            try:
                px = self._px(coin)
            except RuntimeError:
                px = p["entry_px"]
            sign = 1 if p["side"] == "long" else -1
            u += (px - p["entry_px"]) * p["size"] * sign
        return u

    def _margin_used(self) -> float:
        return sum(p["size"] * p["entry_px"] / max(int(p.get("leverage") or 1), 1) for p in self.pos.values())

    # ---------- BaseExecutor ----------
    def equity(self) -> float:
        with self.lock:
            return self.cash + self._unrealized()

    def positions(self) -> dict[str, ExchangePosition]:
        with self.lock:
            out = {}
            for coin, p in self.pos.items():
                try:
                    px = self._px(coin)
                except RuntimeError:
                    px = p["entry_px"]
                sign = 1 if p["side"] == "long" else -1
                lev = int(p.get("leverage") or 1)
                out[coin] = ExchangePosition(
                    coin=coin, szi=p["size"] * sign, entry_px=p["entry_px"],
                    unrealized_pnl=(px - p["entry_px"]) * p["size"] * sign,
                    liquidation_px=None, leverage=lev, margin_used=p["size"] * p["entry_px"] / max(lev, 1),
                )
            return out

    def open_orders(self) -> list[dict]:
        with self.lock:
            return [{
                "coin": o["coin"], "oid": oid, "side": "B" if o["is_buy"] else "A", "is_buy": o["is_buy"],
                "sz": o["sz"], "isTrigger": True, "triggerPx": o["triggerPx"],
                "orderType": "Stop Market" if o["tpsl"] == "sl" else "Take Profit Market",
                "reduceOnly": True, "isPositionTpsl": True, "tpsl": o["tpsl"],
            } for oid, o in self.orders.items()]

    def open_position(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None,
                      leverage: int) -> OrderResult:
        with self.lock:
            try:
                px = self._px(coin)
            except RuntimeError as e:
                return OrderResult(ok=False, error=f"模拟盘：{e}")
            if coin in self.pos:
                return OrderResult(ok=False, error=f"模拟盘：{coin} 已有持仓")
            size = round_sz(size, self._sz_dec(coin))
            if size <= 0:
                return OrderResult(ok=False, error="模拟盘：数量为 0")
            slip = self._slip()
            fill = px * (1 + slip) if is_long else px * (1 - slip)
            notional = size * fill
            if notional < MIN_NOTIONAL_USD:
                return OrderResult(ok=False, error=f"模拟盘：订单名义价值 ${notional:.2f} 低于最小 $10")
            if sl is None or (is_long and sl >= fill) or ((not is_long) and sl <= fill):
                return OrderResult(ok=False, error=f"模拟盘：止损价 {sl} 无效（成交价 {fill:.6g}），拒绝开仓")
            lev = max(int(leverage or 1), 1)
            free = self.equity() - self._margin_used()
            if notional / lev > free:
                return OrderResult(ok=False, error=f"模拟盘：保证金不足（需要 {notional / lev:.2f}，可用 {free:.2f}）")
            fee = self._fee(notional)
            self.cash -= fee
            self.fees_paid += fee
            now = int(time.time() * 1000)
            self.pos[coin] = {"side": "long" if is_long else "short", "size": size, "entry_px": fill,
                              "leverage": lev, "opened_ms": now, "fees": fee}
            sl_oid = self._add_trigger(coin, "sl", sl, size, not is_long)
            tp_oid = None
            if tp is not None and ((is_long and tp > fill) or ((not is_long) and tp < fill)):
                tp_oid = self._add_trigger(coin, "tp", tp, size, not is_long)
            oid = self._new_oid()
            self.last_px[coin] = px
            self._save()
            log.info("[模拟盘 %s] 开%s %s %s @ %.6g（SL %s，TP %s，手续费 %.4f）", self.name,
                     "多" if is_long else "空", coin, size, fill, sl, tp, fee)
            return OrderResult(ok=True, filled_sz=size, avg_px=fill, oid=oid, sl_oid=sl_oid, tp_oid=tp_oid,
                               raw={"fee": fee})

    def _close(self, coin: str, size: float | None, px: float, reason: str, apply_slip: bool = True,
               ts_ms: int | None = None) -> dict | None:
        p = self.pos.get(coin)
        if not p:
            return None
        is_long = p["side"] == "long"
        sz = p["size"] if size is None else min(round_sz(size, self._sz_dec(coin)), p["size"])
        if sz <= 0:
            return None
        slip = self._slip(ts_ms) if apply_slip else 0.0
        fill = px * (1 - slip) if is_long else px * (1 + slip)
        sign = 1 if is_long else -1
        gross = (fill - p["entry_px"]) * sz * sign
        fee = self._fee(sz * fill)
        self.cash += gross - fee
        self.realized += gross - fee
        self.fees_paid += fee
        remaining = round(p["size"] - sz, 12)
        if remaining <= 1e-12:
            self.pos.pop(coin, None)
            self._cancel_coin_triggers(coin)
        else:
            p["size"] = remaining
            for o in self.orders.values():   # 触发单数量跟随剩余仓位
                if o["coin"] == coin:
                    o["sz"] = min(o["sz"], remaining)
        self.last_px[coin] = px
        log.info("[模拟盘 %s] 平仓 %s %s @ %.6g，盈亏 %.4f（%s）", self.name, coin, sz, fill, gross - fee, reason)
        return {"coin": coin, "side": p["side"], "size": sz, "px": fill, "entry_px": p["entry_px"],
                "pnl": gross - fee, "fee": fee, "opened_ms": p.get("opened_ms"), "remaining": max(remaining, 0.0)}

    def close_position(self, coin: str, size: float | None = None, reason: str = "") -> OrderResult:
        with self.lock:
            if coin not in self.pos:
                self._cancel_coin_triggers(coin)
                self._save()
                return OrderResult(ok=True, filled_sz=0.0, error=None, raw={"note": "无持仓"})
            try:
                px = self._px(coin)
            except RuntimeError as e:
                return OrderResult(ok=False, error=f"模拟盘：{e}")
            ev = self._close(coin, size, px, reason or "主动平仓")
            self._save()
            if not ev:
                return OrderResult(ok=False, error="模拟盘：平仓数量为 0")
            return OrderResult(ok=True, filled_sz=ev["size"], avg_px=ev["px"], raw=ev)

    def replace_stop(self, coin: str, is_long: bool, size: float, new_sl: float,
                     old_oid: int | None) -> OrderResult:
        with self.lock:
            p = self.pos.get(coin)
            if not p:
                return OrderResult(ok=False, error=f"模拟盘：{coin} 无持仓，无法移动止损")
            px = self.last_px.get(coin) or self._px(coin)
            if (is_long and new_sl >= px) or ((not is_long) and new_sl <= px):
                return OrderResult(ok=False, error=f"模拟盘：新止损 {new_sl} 已越过当前价 {px}")
            new_oid = self._add_trigger(coin, "sl", new_sl, min(size, p["size"]), not is_long)
            if old_oid is not None:
                self.orders.pop(int(old_oid), None)
            else:
                for oid in [k for k, v in self.orders.items() if v["coin"] == coin and v["tpsl"] == "sl" and k != new_oid]:
                    self.orders.pop(oid, None)
            self._save()
            return OrderResult(ok=True, sl_oid=new_oid)

    def ensure_protection(self, coin: str, is_long: bool, size: float, sl: float, tp: float | None) -> OrderResult:
        with self.lock:
            p = self.pos.get(coin)
            if not p:
                return OrderResult(ok=False, error=f"模拟盘：{coin} 无持仓")
            placed = []
            sls = [(k, v) for k, v in self.orders.items() if v["coin"] == coin and v["tpsl"] == "sl"]
            cover = sum(v["sz"] for _, v in sls)
            if cover + 1e-12 < p["size"] or not sls:
                self._cancel_coin_triggers(coin, "sl")
                sl_oid = self._add_trigger(coin, "sl", sl, p["size"], not is_long)
                placed.append("sl")
            else:
                sl_oid = sls[0][0]
                for _, v in sls:
                    v["sz"] = min(v["sz"], p["size"])
            tps = [k for k, v in self.orders.items() if v["coin"] == coin and v["tpsl"] == "tp"]
            tp_oid = tps[0] if tps else None
            if tp is not None and not tps:
                tp_oid = self._add_trigger(coin, "tp", tp, p["size"], not is_long)
                placed.append("tp")
            self._save()
            return OrderResult(ok=True, sl_oid=sl_oid, tp_oid=tp_oid, raw={"placed": placed} if placed else None)

    def cancel_all(self, coin: str | None = None) -> None:
        with self.lock:
            if coin is None:
                self.orders.clear()
            else:
                self._cancel_coin_triggers(coin)
            self._save()

    def on_price(self, coin: str, px: float, ts_ms: int) -> list[dict]:
        """检查 TP/SL 触发。跳空越过触发价时按当前价（而非触发价）成交。"""
        events: list[dict] = []
        if not px or px <= 0:
            return events
        with self.lock:
            self.last_px[coin] = float(px)
            p = self.pos.get(coin)
            if not p:
                return events
            is_long = p["side"] == "long"
            hit = None
            for oid, o in sorted(self.orders.items()):
                if o["coin"] != coin:
                    continue
                trig = o["triggerPx"]
                if o["tpsl"] == "sl" and ((is_long and px <= trig) or ((not is_long) and px >= trig)):
                    hit = ("sl", oid, o)
                    break   # 止损优先
                if o["tpsl"] == "tp" and ((is_long and px >= trig) or ((not is_long) and px <= trig)):
                    hit = hit or ("tp", oid, o)
            if hit:
                reason, hit_oid, o = hit
                self.orders.pop(hit_oid, None)
                ev = self._close(coin, o["sz"], float(px), "止损触发" if reason == "sl" else "止盈触发", ts_ms=ts_ms)
                if ev:
                    events.append({"coin": coin, "reason": reason, "px": ev["px"], "size": ev["size"],
                                   "pnl": ev["pnl"], "side": ev["side"], "entry_px": ev["entry_px"],
                                   "fee": ev["fee"], "opened_ms": ev["opened_ms"], "trigger_px": o["triggerPx"],
                                   "ts": ts_ms})
                self._save()
        return events
