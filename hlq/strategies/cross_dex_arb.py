"""跨 DEX 同名合约价差套利（例如 xyz:NVDA vs io:NVDA）。

spread_bps = (pxA / pxB - 1) * 1e4，A = params.dexs 中排在前面的 DEX。
  - spread >  entry_bps → 做空 A、做多 B（open_short_a，dir = -1）
  - spread < -entry_bps → 做多 A、做空 B（open_long_a，dir = +1）
持仓时平仓条件（任一满足）：
  - 价差收敛：dir=-1 时 spread <= exit_bps；dir=+1 时 spread >= -exit_bps
    （包含 |spread| < exit_bps，也覆盖价差一步越过 0 轴到对侧的情况）；
  - 止损：价差朝不利方向扩大到 stop_bps 以上（dir=-1: spread > stop_bps；dir=+1: spread < -stop_bps）；
  - 超时：held_ms > max_hold_minutes。
"""
from __future__ import annotations

import logging

from ..market import AssetInfo, MarketData
from ..types import PairSignal
from ._util import fnum
from .base import PairStrategy

log = logging.getLogger("hlq.strategy.arb")


class CrossDexArb(PairStrategy):
    type = "cross_dex_arb"

    def __init__(self, name: str, cfg: dict):
        super().__init__(name, cfg)
        p = self.params
        self.dexs: list[str] = list(p.get("dexs") or ["xyz", "io"])
        self.entry_bps = fnum(p.get("entry_bps"), 25)
        self.exit_bps = fnum(p.get("exit_bps"), 5)
        self.stop_bps = fnum(p.get("stop_bps"), 80)
        self.max_hold_ms = int(fnum(p.get("max_hold_minutes"), 720) * 60_000)
        self.notional_usd = fnum(p.get("notional_usd"), 500)
        self.min_leg_day_vlm = fnum(p.get("min_leg_day_vlm"), 0)

    # ---------- 纯函数：回测与实盘共用 ----------
    def decide(self, spread_bps: float, open_dir: int, held_ms: int) -> str | None:
        s = fnum(spread_bps, float("nan"))
        if s != s:  # NaN：数据无效，不动作
            return None
        if open_dir == 0:
            if s > self.entry_bps:
                return "open_short_a"
            if s < -self.entry_bps:
                return "open_long_a"
            return None
        if self.max_hold_ms > 0 and held_ms > self.max_hold_ms:
            return "close"
        if open_dir < 0:      # 已做空 A：等价差回落
            if s <= self.exit_bps or s > self.stop_bps:
                return "close"
        else:                 # 已做多 A：等价差回升
            if s >= -self.exit_bps or s < -self.stop_bps:
                return "close"
        return None

    # ---------- 实盘评估 ----------
    def legs(self, market: MarketData, ticker: str) -> tuple[AssetInfo, AssetInfo] | None:
        """返回 (A, B)：两条腿抵押品相同、24h 成交额都达标；A 为 dexs 中排前的 DEX。"""
        found = market.same_ticker(ticker, self.dexs)
        by_dex: dict[str, AssetInfo] = {}
        for a in found:
            by_dex.setdefault(a.dex, a)
        ordered = [by_dex[d] for d in self.dexs if d in by_dex]
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                a, b = ordered[i], ordered[j]
                if a.collateral != b.collateral:
                    continue
                if a.day_vlm < self.min_leg_day_vlm or b.day_vlm < self.min_leg_day_vlm:
                    continue
                return a, b
        return None

    @staticmethod
    def _px(market: MarketData, a: AssetInfo, impact: float) -> float:
        if impact and impact > 0:
            return impact
        try:
            return fnum(market.price(a.coin), 0.0)
        except KeyError:
            return fnum(a.px, 0.0)

    def exec_spreads(self, market: MarketData, a: AssetInfo, b: AssetInfo) -> tuple[float, float] | None:
        """可成交价差 (s_short_a, s_long_a)，单位 bp：
        s_short_a = A.impact_bid / B.impact_ask - 1（卖 A 买 B 的实际价差）；
        s_long_a  = A.impact_ask / B.impact_bid - 1（买 A 卖 B 的实际价差）。"""
        a_bid = self._px(market, a, a.impact_bid)
        a_ask = self._px(market, a, a.impact_ask)
        b_bid = self._px(market, b, b.impact_bid)
        b_ask = self._px(market, b, b.impact_ask)
        if min(a_bid, a_ask, b_bid, b_ask) <= 0:
            return None
        return (a_bid / b_ask - 1) * 1e4, (a_ask / b_bid - 1) * 1e4

    def evaluate(self, market: MarketData, universe: list[str], open_pairs: dict[str, dict],
                 now_ms: int) -> list[PairSignal]:
        out: list[PairSignal] = []
        tickers: list[str] = []
        for u in universe or []:
            t = str(u).split(":", 1)[-1]
            if t and t not in tickers:
                tickers.append(t)
        # 已开配对中涉及但不在 universe 的 ticker 也要评估（保证能平仓）
        for p in (open_pairs or {}).values():
            t = str(p.get("ticker", "")).split(":", 1)[-1]
            if t and t not in tickers:
                tickers.append(t)

        for ticker in tickers:
            mine = {pid: p for pid, p in (open_pairs or {}).items()
                    if str(p.get("ticker", "")).split(":", 1)[-1] == ticker}
            if mine:
                for pid, p in mine.items():
                    sig = self._eval_close(market, ticker, pid, p, now_ms)
                    if sig:
                        out.append(sig)
                continue
            try:
                legs = self.legs(market, ticker)
            except Exception as e:  # noqa: BLE001
                log.warning("配对 %s 查找腿失败: %s", ticker, e)
                continue
            if not legs:
                continue
            a, b = legs
            sp = self.exec_spreads(market, a, b)
            if not sp:
                continue
            s_short, s_long = sp
            # 开仓判断：A 贵用卖 A 买 B 的价差；A 便宜用买 A 卖 B 的价差
            s = s_short if s_short > 0 else (s_long if s_long < 0 else 0.0)
            act = self.decide(s, 0, 0)
            if act == "open_short_a":
                out.append(PairSignal(self.name, ticker, "open", long_coin=b.coin, short_coin=a.coin,
                                      notional_usd=self.notional_usd, spread_bps=s,
                                      pair_id=f"{self.name}:{ticker}:{now_ms}",
                                      reason=f"{a.coin} 比 {b.coin} 贵 {s:.1f}bp"))
            elif act == "open_long_a":
                out.append(PairSignal(self.name, ticker, "open", long_coin=a.coin, short_coin=b.coin,
                                      notional_usd=self.notional_usd, spread_bps=s,
                                      pair_id=f"{self.name}:{ticker}:{now_ms}",
                                      reason=f"{a.coin} 比 {b.coin} 便宜 {-s:.1f}bp"))
        return out

    def _eval_close(self, market: MarketData, ticker: str, pid: str, p: dict, now_ms: int) -> PairSignal | None:
        long_coin, short_coin = p.get("long_coin"), p.get("short_coin")
        try:
            dir_ = int(p.get("dir", 0))
        except (TypeError, ValueError):
            dir_ = 0
        opened = int(fnum(p.get("opened_ms"), now_ms))
        held = max(0, now_ms - opened)
        a_coin, b_coin = (long_coin, short_coin) if dir_ > 0 else (short_coin, long_coin)
        a = market.assets.get(a_coin) if a_coin else None
        b = market.assets.get(b_coin) if b_coin else None
        act = None
        s = 0.0
        if a is None or b is None or dir_ == 0:
            # 元数据缺失：只能按超时规则处理
            if self.max_hold_ms > 0 and held > self.max_hold_ms:
                act = "close"
        else:
            sp = self.exec_spreads(market, a, b)
            if sp is None:
                if self.max_hold_ms > 0 and held > self.max_hold_ms:
                    act = "close"
            else:
                # 平仓的可成交价差：做空 A 的仓位平仓 = 买 A 卖 B（s_long_a）；反之 s_short_a
                s = sp[1] if dir_ < 0 else sp[0]
                act = self.decide(s, dir_, held)
        if act != "close":
            return None
        return PairSignal(self.name, ticker, "close", long_coin=long_coin, short_coin=short_coin,
                          notional_usd=fnum(p.get("notional_usd"), self.notional_usd),
                          spread_bps=s, pair_id=pid, reason=f"平仓 价差={s:.1f}bp 持仓{held / 60000:.0f}分钟")
