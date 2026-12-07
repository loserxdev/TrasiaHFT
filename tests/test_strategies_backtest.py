"""策略与回测器单元测试（合成 K 线，不访问网络）。运行：.venv/bin/python -m unittest"""
from __future__ import annotations

import math
import random
import unittest
from datetime import datetime

from hlq.backtest import BacktestResult, run_backtest, run_pair_backtest, session_group
from hlq.market import AssetInfo, Candle
from hlq.strategies import STRATEGY_CLASSES, build_strategy
from hlq.strategies.base import NY, Strategy
from hlq.strategies.cross_dex_arb import CrossDexArb
from hlq.types import ExitSignal, ManagedPosition, Signal

M5 = 300_000
H1 = 3_600_000
COSTS0 = {"taker_fee_bps": 0, "slippage_bps": 0}
RISK = {"risk_per_trade_pct": 1.0, "max_notional_per_symbol_usd": 1e12, "max_leverage": 1000}


def ny_ms(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=NY).timestamp() * 1000)


def mk(t, o, h, l, c, v=1.0) -> Candle:
    return Candle(t, o, h, l, c, v)


def wave_candles(n=600, step=H1, seed=1, t0=None) -> list[Candle]:
    """带趋势 + 正弦 + 噪声的合成 K 线。"""
    rnd = random.Random(seed)
    t0 = t0 or ny_ms(2026, 6, 1, 0, 0)
    out, px = [], 100.0
    for i in range(n):
        drift = 0.6 * math.sin(i / 25) + rnd.gauss(0, 0.4)
        o = px
        c = max(1.0, px + drift)
        h = max(o, c) + abs(rnd.gauss(0, 0.3))
        l = min(o, c) - abs(rnd.gauss(0, 0.3))
        out.append(mk(t0 + i * step, o, h, max(0.5, l), c))
        px = c
    return out


class OneShot(Strategy):
    """测试桩：在指定 K 线收盘时发出给定信号。"""
    type = "stub"

    def __init__(self, at_t: int, sig: Signal | None = None, exit_at: int | None = None,
                 sessions=None, interval="1h", leverage=3):
        super().__init__("stub", {"interval": interval, "sessions": sessions, "leverage": leverage})
        self.at_t, self.sig, self.exit_at = at_t, sig, exit_at

    def warmup_bars(self):
        return 1

    def on_bar(self, coin, candles, pos, now_ms):
        if pos is not None:
            ex = self.time_exit(coin, pos, now_ms)
            if ex:
                return ex
            if self.exit_at is not None and candles[-1].t == self.exit_at:
                return ExitSignal(coin, self.name, "测试离场")
            return None
        if candles[-1].t == self.at_t and self.sig:
            return self.sig
        return None


def flat_bars(n, px=100.0, step=H1, t0=1_700_000_000_000):
    return [mk(t0 + i * step, px, px + 0.1, px - 0.1, px) for i in range(n)]


# ------------------------------------------------------------------ 策略
class TestStrategies(unittest.TestCase):
    def scan(self, strat, candles, now_fn=None):
        sigs = []
        w = strat.warmup_bars()
        for i in range(w, len(candles) + 1):
            win = candles[:i]
            now = (now_fn or (lambda c: c.t + strat.bar_ms))(win[-1])
            r = strat.on_bar("X", win, None, now)
            if isinstance(r, Signal):
                sigs.append((i, r))
        return sigs

    def test_registry(self):
        self.assertEqual(set(STRATEGY_CLASSES), {"trend_structure", "trend_ema", "mean_revert", "orb_breakout",
                                                  "cross_dex_arb"})
        with self.assertRaises(ValueError):
            build_strategy("x", {"type": "nope"})

    def test_trend_ema_signals(self):
        s = build_strategy("t", {"type": "trend_ema", "interval": "1h", "params": {
            "fast": 5, "slow": 12, "trend": 30, "atr_period": 14, "sl_atr": 2, "tp_atr": 4,
            "trail_atr": 2.5, "max_hold_bars": 10}})
        self.assertEqual(s.warmup_bars(), 32)
        sigs = self.scan(s, wave_candles())
        self.assertTrue(sigs, "趋势策略应产生信号")
        for _, g in sigs:
            if g.side == "long":
                self.assertLess(g.sl, g.entry)
                self.assertGreater(g.tp, g.entry)
            else:
                self.assertGreater(g.sl, g.entry)
                self.assertLess(g.tp, g.entry)
            self.assertEqual(g.max_hold_ms, 10 * H1)
            self.assertGreater(g.trail_dist, 0)

    def test_trend_reverse_cross_exit(self):
        s = build_strategy("t", {"type": "trend_ema", "interval": "1h", "params": {
            "fast": 3, "slow": 6, "trend": 0, "atr_period": 5}})
        cs = [mk(i * H1, 100 + i, 101 + i, 99 + i, 100 + i) for i in range(20)]
        cs += [mk((20 + i) * H1, 119 - 3 * i, 120 - 3 * i, 117 - 3 * i, 118 - 3 * i) for i in range(10)]
        pos = ManagedPosition("X", "long", 1, 100, 90, None, "t", 0)
        exits = [s.on_bar("X", cs[:i], pos, cs[i - 1].t + H1) for i in range(s.warmup_bars(), len(cs) + 1)]
        self.assertTrue(any(isinstance(e, ExitSignal) for e in exits))

    def test_mean_revert_signals_and_mid_tp(self):
        s = build_strategy("m", {"type": "mean_revert", "interval": "1h", "params": {
            "bb_period": 20, "bb_std": 2.0, "rsi_period": 14, "rsi_low": 30, "rsi_high": 70,
            "atr_period": 14, "sl_atr": 1.5, "tp": "mid", "max_hold_bars": 5}})
        cs = flat_bars(40, 100.0)
        cs = [mk(c.t, 100, 100.5 + (i % 3) * 0.1, 99.5, 100 + ((i % 2) - 0.5) * 0.2) for i, c in enumerate(cs)]
        t = cs[-1].t
        for k in range(4):   # 急跌
            p = 99 - 2 * k
            cs.append(mk(t + (k + 1) * H1, p + 1, p + 1, p - 1, p - 0.8))
        sigs = self.scan(s, cs)
        self.assertTrue(sigs and sigs[0][1].side == "long")
        g = sigs[0][1]
        self.assertGreater(g.tp, g.entry)          # 中轨在上方
        self.assertLess(g.sl, g.entry)
        # 持仓中回到中轨 → 离场
        pos = ManagedPosition("X", "long", 1, g.entry, g.sl, g.tp, "m", cs[-1].t + H1)
        back = cs + [mk(cs[-1].t + H1, 95, 101, 95, 100.5)]
        self.assertIsInstance(s.on_bar("X", back, pos, back[-1].t + H1), ExitSignal)

    def test_mean_revert_tp_atr_number(self):
        s = build_strategy("m", {"type": "mean_revert", "interval": "1h", "params": {
            "bb_period": 20, "bb_std": 2.0, "rsi_low": 30, "rsi_high": 70, "tp": 2}})
        cs = flat_bars(40, 100.0)
        cs = [mk(c.t, 100, 100.4, 99.6, 100 + ((i % 2) - 0.5) * 0.2) for i, c in enumerate(cs)]
        for k in range(4):   # 急涨 → 做空
            p = 101 + 2 * k
            cs.append(mk(cs[-1].t + H1, p - 1, p + 1, p - 1, p + 0.8))
        sigs = self.scan(s, cs)
        self.assertTrue(sigs)
        g = sigs[0][1]
        self.assertEqual(g.side, "short")
        self.assertAlmostEqual(g.entry - g.tp, 2 * g.meta["atr"])

    def test_orb_signal_once_per_day_and_flat(self):
        s = build_strategy("o", {"type": "orb_breakout", "interval": "5m", "params": {
            "range_minutes": 30, "buffer_pct": 0.05, "sl": "range_mid", "rr": 2.0, "flat_at_et": "15:50"}})
        t0 = ny_ms(2026, 12, 8, 2, 50)   # 周二
        cs = [mk(t0 + i * M5, 100, 100.2, 99.8, 100) for i in range(80)]     # 夜盘/盘前
        r0 = cs[-1].t + M5
        self.assertEqual(r0, ny_ms(2026, 12, 8, 9, 30))
        for i in range(6):   # 开盘区间 99~101
            cs.append(mk(r0 + i * M5, 100, 101, 99, 100))
        cs.append(mk(r0 + 6 * M5, 100, 102, 100, 101.5))   # 10:00 突破
        sigs = self.scan(s, cs, now_fn=lambda c: c.t + M5)
        self.assertEqual(len(sigs), 1)
        g = sigs[0][1]
        self.assertEqual(g.side, "long")
        self.assertAlmostEqual(g.sl, 100.0)
        self.assertAlmostEqual(g.tp, 101.5 + 2 * 1.5)
        # 再次突破（同一交易日）→ 不再开仓
        cs.append(mk(r0 + 7 * M5, 101.5, 103, 101, 102.5))
        self.assertIsNone(s.on_bar("X", cs, None, cs[-1].t + M5))
        # flat 时间平仓
        pos = ManagedPosition("X", "long", 1, 101.6, 100, 104.6, "o", r0 + 7 * M5)
        self.assertIsNone(s.on_bar("X", cs, pos, ny_ms(2026, 12, 8, 15, 45)))
        self.assertIsInstance(s.on_bar("X", cs, pos, ny_ms(2026, 12, 8, 15, 50)), ExitSignal)
        # 夜盘 21:00 后归属下一交易日 → 跨交易日平仓
        self.assertIsInstance(s.on_bar("X", cs, pos, ny_ms(2026, 12, 8, 21, 5)), ExitSignal)

    def test_orb_range_opposite_and_short(self):
        s = build_strategy("o", {"type": "orb_breakout", "interval": "5m", "params": {
            "range_minutes": 30, "buffer_pct": 0, "sl": "range_opposite", "rr": 1.0}})
        r0 = ny_ms(2026, 12, 9, 9, 30)
        cs = [mk(r0 - (20 - i) * M5, 100, 100.2, 99.8, 100) for i in range(20)]
        cs += [mk(r0 + i * M5, 100, 101, 99, 100) for i in range(6)]
        cs.append(mk(r0 + 6 * M5, 99.5, 99.5, 97.5, 98))
        g = s.on_bar("X", cs, None, cs[-1].t + M5)
        self.assertIsInstance(g, Signal)
        self.assertEqual(g.side, "short")
        self.assertAlmostEqual(g.sl, 101)
        self.assertAlmostEqual(g.tp, 95)

    def test_orb_weekend_and_large_interval(self):
        s = build_strategy("o", {"type": "orb_breakout", "interval": "5m", "params": {}})
        sat = ny_ms(2026, 12, 12, 10, 30)
        cs = [mk(sat - (100 - i) * M5, 100, 105, 95, 100) for i in range(100)]
        self.assertIsNone(s.on_bar("X", cs, None, sat))
        s2 = build_strategy("o", {"type": "orb_breakout", "interval": "1h", "params": {}})
        self.assertIsNone(s2.on_bar("X", wave_candles(50), None, 0))

    def test_edge_cases_no_crash(self):
        for name, extra in [("trend_ema", {}), ("mean_revert", {}), ("orb_breakout", {"interval": "5m"})]:
            s = build_strategy(name, {"type": name, "interval": extra.get("interval", "1h"), "params": {}})
            self.assertIsNone(s.on_bar("X", [], None, 0))
            zeros = [mk(i * H1, 0, 0, 0, 0) for i in range(300)]
            self.assertIsNone(s.on_bar("X", zeros, None, 300 * H1))
            flat = flat_bars(300)
            flat = [mk(c.t, 100, 100, 100, 100) for c in flat]   # ATR = 0
            self.assertIsNone(s.on_bar("X", flat, None, flat[-1].t + H1))
            r = run_backtest(s, "X", [], COSTS0, RISK)
            self.assertEqual(r.summary()["交易数"], 0)
            run_backtest(s, "X", zeros, COSTS0, RISK).summary()

    def test_no_lookahead(self):
        """截断数据得到的信号与完整数据前缀一致；回测交易记录为完整数据的前缀。"""
        cs = wave_candles(600, seed=1)
        cfgs = [
            {"type": "trend_ema", "interval": "1h", "params": {"fast": 5, "slow": 12, "trend": 30}},
            {"type": "mean_revert", "interval": "1h", "params": {"bb_std": 1.5, "rsi_low": 40, "rsi_high": 60}},
        ]
        for cfg in cfgs:
            s = build_strategy(cfg["type"], cfg)
            full = run_backtest(s, "X", cs, COSTS0, RISK)
            part = run_backtest(s, "X", cs[:400], COSTS0, RISK)
            pt = [t for t in part.trades if t.reason != "回测结束平仓"]
            self.assertTrue(pt, cfg["type"])
            for a, b in zip(pt, full.trades):
                self.assertEqual((a.opened_ms, a.closed_ms, a.side, round(a.entry_px, 9)),
                                 (b.opened_ms, b.closed_ms, b.side, round(b.entry_px, 9)))
            # 篡改未来数据不影响过去的决策
            mutated = cs[:300] + [mk(c.t, c.o * 3, c.h * 3, c.l * 3, c.c * 3) for c in cs[300:]]
            for i in range(s.warmup_bars(), 300):
                self.assertEqual(repr(s.on_bar("X", cs[:i], None, cs[i - 1].t + H1)),
                                 repr(s.on_bar("X", mutated[:i], None, mutated[i - 1].t + H1)))


# ------------------------------------------------------------------ 回测撮合
class TestBacktestMechanics(unittest.TestCase):
    def setUp(self):
        self.cs = flat_bars(10)

    def run1(self, cs, sig, costs=COSTS0, **kw):
        st = OneShot(cs[2].t, sig, **kw)
        return run_backtest(st, "X", cs, costs, RISK, 10000)

    def test_tp_hit(self):
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 100, 106, 99.5, 105)
        r = self.run1(cs, Signal("X", "long", 100, 95, 105, "stub"))
        self.assertEqual(len(r.trades), 1)
        t = r.trades[0]
        self.assertEqual(t.reason, "止盈")
        self.assertEqual(t.opened_ms, cs[3].t)        # 下一根开盘成交
        self.assertAlmostEqual(t.exit_px, 105)
        self.assertAlmostEqual(t.size, 10000 * 0.01 / 5)
        self.assertAlmostEqual(t.pnl, 20 * 5)

    def test_sl_hit_short(self):
        cs = self.cs[:]
        cs[5] = mk(cs[5].t, 100, 105.5, 99.9, 104)
        r = self.run1(cs, Signal("X", "short", 100, 105, 90, "stub"))
        self.assertEqual(r.trades[0].reason, "止损")
        self.assertAlmostEqual(r.trades[0].exit_px, 105)
        self.assertAlmostEqual(r.trades[0].pnl, -100)

    def test_same_bar_both_hit_is_sl(self):
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 100, 106, 94, 100)
        r = self.run1(cs, Signal("X", "long", 100, 95, 105, "stub"))
        self.assertEqual(r.trades[0].reason, "止损(同根双触)")
        self.assertAlmostEqual(r.trades[0].exit_px, 95)

    def test_gap_through_stop_fills_at_open(self):
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 90, 91, 89, 90)
        r = self.run1(cs, Signal("X", "long", 100, 95, 105, "stub"))
        t = r.trades[0]
        self.assertEqual(t.reason, "跳空止损")
        self.assertAlmostEqual(t.exit_px, 90)
        self.assertAlmostEqual(t.pnl, -200)    # 跳空损失超过 1R

    def test_entry_gap_beyond_sl_skipped(self):
        cs = self.cs[:]
        cs[3] = mk(cs[3].t, 94, 94.5, 93, 94)
        r = self.run1(cs, Signal("X", "long", 100, 95, 105, "stub"))
        self.assertEqual(len(r.trades), 0)

    def test_trailing_stop(self):
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 100, 108, 100, 107)     # 浮盈 8 > 1R(5) → 激活，sl = 108-3 = 105
        cs[5] = mk(cs[5].t, 107, 107.5, 104, 104.5)  # 触发移动止损 105
        r = self.run1(cs, Signal("X", "long", 100, 95, None, "stub", trail_dist=3))
        t = r.trades[0]
        self.assertEqual(t.reason, "移动止损")
        self.assertAlmostEqual(t.exit_px, 105)
        self.assertGreater(t.pnl, 0)

    def test_exit_signal_next_open_and_fees(self):
        cs = self.cs[:]
        cs[6] = mk(cs[6].t, 102, 102.1, 101.9, 102)
        r = self.run1(cs, Signal("X", "long", 100, 95, None, "stub"),
                      costs={"taker_fee_bps": 10, "slippage_bps": 0}, exit_at=cs[5].t)
        t = r.trades[0]
        self.assertEqual(t.reason, "测试离场")
        self.assertEqual(t.closed_ms, cs[6].t)
        self.assertAlmostEqual(t.exit_px, 102)
        self.assertAlmostEqual(t.fees, t.size * (100 + 102) * 0.001)
        self.assertAlmostEqual(r.final_equity, 10000 + t.pnl)

    def test_max_hold(self):
        r = self.run1(self.cs, Signal("X", "long", 100, 95, None, "stub", max_hold_ms=2 * H1))
        t = r.trades[0]
        self.assertEqual(t.reason, "max_hold")
        self.assertEqual(t.closed_ms - t.opened_ms, 2 * H1)

    def test_slippage_and_caps(self):
        risk = dict(RISK, max_notional_per_symbol_usd=1000)
        st = OneShot(self.cs[2].t, Signal("X", "long", 100, 99.9, None, "stub"))
        r = run_backtest(st, "X", self.cs, {"taker_fee_bps": 0, "slippage_bps": 10}, risk, 10000)
        t = r.trades[0]
        self.assertAlmostEqual(t.entry_px, 100 * 1.001)
        self.assertAlmostEqual(t.size * t.entry_px, 1000)

    def test_session_filter_blocks_entry(self):
        # 22:00 ET（夜盘）发出信号，策略只允许 us_regular → 不开仓
        t0 = ny_ms(2026, 12, 8, 19, 0)
        cs = flat_bars(10, t0=t0)
        sig = Signal("X", "long", 100, 95, None, "stub")
        r = run_backtest(OneShot(cs[2].t, sig, sessions=["us_regular"]), "X", cs, COSTS0, RISK)
        self.assertEqual(len(r.trades), 0)
        self.assertIn("时段过滤", r.summary()["备注"])
        r2 = run_backtest(OneShot(cs[2].t, sig, sessions=["us_overnight"]), "X", cs, COSTS0, RISK)
        self.assertEqual(len(r2.trades), 1)
        self.assertEqual(r2.summary()["夜盘笔数"], 1)

    def test_far_stop_reduces_leverage_no_liquidation(self):
        # 止损 10% 远：10x 杠杆下强平价(95)比止损(90)更近 → 按笔安全杠杆降为 floor(1/(0.1×1.2+0.05)) = 5x，
        # 强平价变为 100×(1-0.2+0.05)=85，止损 90 先触发
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 100, 100.2, 89, 89.5)
        st = OneShot(cs[2].t, Signal("X", "long", 100, 90, None, "stub"), leverage=10)
        r = run_backtest(st, "X", cs, COSTS0, dict(RISK, max_leverage=20, risk_per_trade_pct=50), 10000,
                         asset_max_leverage=10)
        t = r.trades[0]
        self.assertEqual(t.reason, "止损")
        self.assertEqual(r.liquidations, 0)
        self.assertLessEqual(t.size * t.entry_px, 5 * 10000 + 1e-6)   # 名义受安全杠杆 5x 限制

    def test_leverage_caps_notional_and_near_stop_no_liq(self):
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 100, 100.2, 94, 94.5)
        # 实际杠杆 = min(策略 3, 账户 20, 品种 50) = 3；止损 99 → 风险仓位 100 单位 = 1 万名义 ≤ 3 万
        st = OneShot(cs[2].t, Signal("X", "long", 100, 99, None, "stub"), leverage=3)
        r = run_backtest(st, "X", cs, COSTS0, dict(RISK, max_leverage=20, risk_per_trade_pct=10), 10000,
                         asset_max_leverage=50)
        self.assertEqual(r.leverage, 3)
        t = r.trades[0]
        self.assertAlmostEqual(t.size * t.entry_px, 30000)   # 受 3×权益 限制
        self.assertEqual(t.reason, "止损")
        self.assertEqual(r.liquidations, 0)

    def test_short_gap_liquidation(self):
        # 极端行情：开盘直接跳空越过强平价（止损 102，安全杠杆 floor(1/(0.02×1.2+0.05))=13→品种上限 10，
        # 强平价 = 100×(1+0.1-0.05)=105），开盘跳到 112 → 按强平计
        cs = self.cs[:]
        cs[4] = mk(cs[4].t, 112, 113, 111, 112)
        st = OneShot(cs[2].t, Signal("X", "short", 100, 102, None, "stub"), leverage=10)
        r = run_backtest(st, "X", cs, COSTS0, dict(RISK, max_leverage=20), 10000, asset_max_leverage=10)
        self.assertEqual(r.trades[0].reason, "强平")
        self.assertAlmostEqual(r.trades[0].exit_px, 105)
        self.assertEqual(r.liquidations, 1)

    def test_metrics_safe(self):
        r = BacktestResult("s", "X", "1h")
        s = r.summary()
        self.assertEqual(s["交易数"], 0)
        self.assertEqual(s["最大回撤%"], 0)
        self.assertEqual(s["夏普"], 0)


class TestSessions(unittest.TestCase):
    def test_session_boundaries(self):
        self.assertEqual(session_group(ny_ms(2026, 12, 8, 9, 29)), "pre")
        self.assertEqual(session_group(ny_ms(2026, 12, 8, 9, 30)), "regular")
        self.assertEqual(session_group(ny_ms(2026, 12, 8, 16, 0)), "post")
        self.assertEqual(session_group(ny_ms(2026, 12, 8, 20, 30)), "halt")       # 日间休市
        self.assertEqual(session_group(ny_ms(2026, 12, 8, 21, 0)), "overnight")
        self.assertEqual(session_group(ny_ms(2026, 12, 9, 3, 59)), "overnight")
        self.assertEqual(session_group(ny_ms(2026, 12, 11, 20, 0)), "halt")       # 周五收盘
        self.assertEqual(session_group(ny_ms(2026, 12, 12, 12, 0)), "halt")       # 周六
        self.assertEqual(session_group(ny_ms(2026, 12, 13, 21, 0)), "overnight")  # 周日夜盘开盘

    def test_mean_revert_session_alias(self):
        s = build_strategy("m", {"type": "mean_revert", "interval": "5m", "sessions": ["us_overnight"]})
        self.assertTrue(s.session_ok(ny_ms(2026, 12, 8, 22, 0)))
        self.assertFalse(s.session_ok(ny_ms(2026, 12, 8, 10, 0)))
        s2 = build_strategy("m", {"type": "mean_revert", "interval": "5m", "sessions": ["us_23x5"]})
        self.assertFalse(s2.session_ok(ny_ms(2026, 12, 8, 20, 30)))
        self.assertTrue(s2.session_ok(ny_ms(2026, 12, 8, 4, 0)))
        d = build_strategy("m", {"type": "mean_revert", "interval": "1d", "sessions": ["us_regular"]})
        self.assertTrue(d.session_ok(ny_ms(2026, 12, 12, 19, 0)))   # 日线跳过会话过滤

    def test_orb_sunday_overnight_not_trading(self):
        s = build_strategy("o", {"type": "orb_breakout", "interval": "5m", "params": {}})
        sun = ny_ms(2026, 12, 13, 21, 30)   # 周日夜盘 → 归属周一，开盘区间未开始
        cs = [mk(sun - (100 - i) * M5, 100, 105, 95, 100) for i in range(100)]
        self.assertIsNone(s.on_bar("X", cs, None, sun + M5))


# ------------------------------------------------------------------ 配对
class FakeMarket:
    def __init__(self, assets):
        self.assets = {a.coin: a for a in assets}

    def same_ticker(self, ticker, dexs):
        return [a for a in self.assets.values() if a.ticker == ticker and a.dex in dexs]

    def price(self, coin):
        return self.assets[coin].px


def asset(coin, dex, bid, ask, vlm=1e8, coll=0, mid=None):
    return AssetInfo(coin=coin, dex=dex, dex_index=1, index=0, sz_decimals=3, max_leverage=10,
                     only_isolated=False, collateral=coll, mid=mid or (bid + ask) / 2,
                     impact_bid=bid, impact_ask=ask, day_vlm=vlm)


class TestPair(unittest.TestCase):
    def setUp(self):
        self.s = CrossDexArb("arb", {"type": "cross_dex_arb", "params": {
            "dexs": ["xyz", "io"], "entry_bps": 25, "exit_bps": 5, "stop_bps": 80,
            "max_hold_minutes": 60, "notional_usd": 500, "min_leg_day_vlm": 1e6}})

    def test_decide(self):
        d = self.s.decide
        self.assertEqual(d(30, 0, 0), "open_short_a")
        self.assertEqual(d(-30, 0, 0), "open_long_a")
        self.assertIsNone(d(20, 0, 0))
        self.assertIsNone(d(25, 0, 0))
        self.assertIsNone(d(20, -1, 1000))
        self.assertEqual(d(4, -1, 1000), "close")
        self.assertEqual(d(-30, -1, 1000), "close")      # 越过 0 轴也平
        self.assertEqual(d(81, -1, 1000), "close")       # 止损
        self.assertIsNone(d(79, -1, 1000))
        self.assertEqual(d(-4, 1, 1000), "close")
        self.assertEqual(d(-81, 1, 1000), "close")
        self.assertIsNone(d(-20, 1, 1000))
        self.assertEqual(d(-20, 1, 61 * 60_000), "close")  # 超时
        self.assertIsNone(d(float("nan"), 0, 0))

    def test_evaluate_open_and_close(self):
        a = asset("xyz:NVDA", "xyz", 100.40, 100.42)
        b = asset("io:NVDA", "io", 100.0, 100.05)
        m = FakeMarket([a, b])
        sigs = self.s.evaluate(m, ["xyz:NVDA"], {}, 1000)
        self.assertEqual(len(sigs), 1)
        g = sigs[0]
        self.assertEqual((g.action, g.short_coin, g.long_coin), ("open", "xyz:NVDA", "io:NVDA"))
        self.assertAlmostEqual(g.spread_bps, (100.40 / 100.05 - 1) * 1e4)
        # 已持仓 → 不重复开；价差收敛 → 平
        op = {"p1": {"ticker": "NVDA", "long_coin": "io:NVDA", "short_coin": "xyz:NVDA", "opened_ms": 0, "dir": -1}}
        self.assertEqual(self.s.evaluate(m, ["xyz:NVDA"], op, 1000), [])
        a.impact_bid, a.impact_ask = 100.02, 100.03
        sigs = self.s.evaluate(m, ["xyz:NVDA"], op, 1000)
        self.assertEqual(len(sigs), 1)
        self.assertEqual((sigs[0].action, sigs[0].pair_id), ("close", "p1"))

    def test_evaluate_filters(self):
        a = asset("xyz:NVDA", "xyz", 101, 101.01)
        self.assertEqual(self.s.evaluate(FakeMarket([a, asset("io:NVDA", "io", 100, 100.01, vlm=10)]),
                                         ["NVDA"], {}, 0), [])
        self.assertEqual(self.s.evaluate(FakeMarket([a, asset("io:NVDA", "io", 100, 100.01, coll=360)]),
                                         ["NVDA"], {}, 0), [])
        # impact 为 0 时退回 market.price
        b = asset("io:NVDA", "io", 0, 0, mid=100)
        sigs = self.s.evaluate(FakeMarket([a, b]), ["NVDA"], {}, 0)
        self.assertEqual(sigs[0].short_coin, "xyz:NVDA")

    def test_pair_backtest(self):
        t0 = 1_700_000_000_000
        pa = [100, 100, 100.5, 100.5, 100.05, 100.0, 100.0]
        ca = [mk(t0 + i * 60_000, p, p, p, p) for i, p in enumerate(pa)]
        cb = [mk(t0 + i * 60_000, 100, 100, 100, 100) for i in range(len(pa))]
        cb.pop(1)   # 缺口：只用对齐的时间戳
        r = run_pair_backtest(self.s, ca, cb, {"taker_fee_bps": 0, "slippage_bps": 0}, 500,
                              coin_a="xyz:NVDA", coin_b="io:NVDA")
        self.assertEqual(len(r.trades), 2)
        self.assertEqual(r.summary()["交易数"], 1)
        rt = r.round_trips()[0]
        # 第 2 根价差 50bp → 第 3 根收盘做空 A；第 4 根价差 5bp(<=exit) → 第 5 根收盘平仓（下一根成交，不偷看）
        self.assertAlmostEqual(rt.pnl, 500 / 100.5 * (100.5 - 100.0), places=6)
        r2 = run_pair_backtest(self.s, ca, cb, {"taker_fee_bps": 4.5, "slippage_bps": 0}, 500)
        self.assertLess(r2.round_trips()[0].pnl, rt.pnl)
        self.assertEqual(run_pair_backtest(self.s, [], cb, {}, 500).summary()["交易数"], 0)


if __name__ == "__main__":
    unittest.main()
