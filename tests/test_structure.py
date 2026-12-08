"""结构识别与趋势结构策略测试：重点验证无未来函数。"""
import math
import random
import unittest

from hlq.market import Candle
from hlq.structure import find_pivots, obos_percentile, regime, resample_daily, trendline
from hlq.strategies.trend_structure import TrendStructure
from hlq.types import Signal, StopUpdate

H4 = 4 * 3600_000


def synth(n=2400, seed=7):
    """带趋势与回调的合成 4h K 线。"""
    random.seed(seed)
    px, out, t0 = 100.0, [], 1_700_000_000_000 // H4 * H4
    for i in range(n):
        drift = 0.0015 * math.sin(i / 180)
        r = drift + random.gauss(0, 0.012)
        o = px
        c = px * math.exp(r)
        h = max(o, c) * (1 + abs(random.gauss(0, 0.004)))
        l = min(o, c) * (1 - abs(random.gauss(0, 0.004)))
        out.append(Candle(t0 + i * H4, o, h, l, c, 1000))
        px = c
    return out


class TestStructure(unittest.TestCase):
    def test_pivots_need_right_confirmation(self):
        cs = synth(300)
        full = find_pivots(cs, 3)
        for cut in range(50, 300, 17):
            part = find_pivots(cs[:cut], 3)
            # 截断数据只能看到 confirmed_at < cut 的波段点，且与完整数据一致
            expect = [p for p in full if p.confirmed_at < cut]
            self.assertEqual([(p.idx, p.kind) for p in part], [(p.idx, p.kind) for p in expect])

    def test_regime_and_trendline(self):
        # 构造明显上升结构
        cs, t = [], 0
        seq = [100, 104, 101, 108, 104, 112, 107, 116, 110, 120]
        for i, v in enumerate(seq):
            for j in range(4):
                cs.append(Candle(t, v, v + 0.5 if j == 1 else v, v - 0.5 if j == 2 else v, v, 1))
                t += 86_400_000
        piv = find_pivots(cs, 2)
        self.assertEqual(regime(piv), 1)
        tl = trendline(piv, "up")
        self.assertIsNotNone(tl)
        self.assertGreater(tl.slope_per_bar, 0)

    def test_obos_percentile_bounds(self):
        closes = [c.c for c in synth(400)]
        p = obos_percentile(closes, 6, 120)
        self.assertTrue(0 <= p <= 1)
        self.assertIsNone(obos_percentile(closes[:50], 6, 120))
        self.assertIsNone(obos_percentile([0.0] * 200, 6, 120))

    def test_resample_daily(self):
        cs = synth(12)
        d = resample_daily(cs)
        self.assertEqual(sum(1 for _ in d), len({c.t // 86_400_000 for c in cs}))
        self.assertEqual(d[0].o, cs[0].o)


class TestTrendStructure(unittest.TestCase):
    CFG = {"type": "trend_structure", "interval": "4h",
           "params": {"min_daily_bars": 60, "long_cycle_days": 120, "trend_only": False}}

    def _signals(self, cs, s):
        out = {}
        lb = s.lookback_bars()
        for i in range(s.warmup_bars(), len(cs)):
            w = cs[max(0, i + 1 - lb): i + 1]
            r = s.on_bar("X", w, None, cs[i].t + s.bar_ms)
            if isinstance(r, Signal):
                out[i] = (r.side, round(r.sl, 8))
        return out

    def test_generates_signals_with_structural_stop(self):
        cs = synth(1600)
        s = TrendStructure("ts", self.CFG)
        sigs = self._signals(cs, s)
        self.assertGreater(len(sigs), 0, "合成数据上应至少产生一个信号")
        for i, (side, sl) in sigs.items():
            px = cs[i].c
            self.assertTrue(sl < px if side == "long" else sl > px)

    def test_no_lookahead(self):
        cs = synth(1600, seed=11)
        s = TrendStructure("ts", self.CFG)
        full = self._signals(cs, s)
        cut = 1300
        part = self._signals(cs[:cut], s)
        self.assertEqual(part, {i: v for i, v in full.items() if i < cut})
        # 篡改未来数据不影响过去信号
        tampered = cs[:cut] + [Candle(c.t, c.o * 3, c.h * 3, c.l * 3, c.c * 3, c.v) for c in cs[cut:]]
        self.assertEqual({i: v for i, v in self._signals(tampered, s).items() if i < cut}, part)

    def test_trend_only_signals_follow_daily_regime(self):
        cs = synth(1600)
        loose = self._signals(cs, TrendStructure("ts", self.CFG))
        cfg = {**self.CFG, "params": {**self.CFG["params"], "trend_only": True}}
        s = TrendStructure("ts", cfg)
        strict_meta = []
        lb = s.lookback_bars()
        for i in range(s.warmup_bars(), len(cs)):
            r = s.on_bar("X", cs[max(0, i + 1 - lb): i + 1], None, cs[i].t + s.bar_ms)
            if isinstance(r, Signal):
                strict_meta.append((r.side, r.meta["regime"]))
        self.assertLessEqual(len(strict_meta), len(loose))
        for side, rg in strict_meta:
            self.assertEqual(rg, 1 if side == "long" else -1)

    def test_breakeven_stop_update(self):
        from hlq.types import ManagedPosition
        cs = synth(1600, seed=3)
        cfg = {**self.CFG, "params": {**self.CFG["params"], "breakeven_r": 0.5, "trail_after_r": 10.0}}
        s = TrendStructure("ts", cfg)
        px = cs[-1].c
        entry = px / 1.06                      # 浮盈 6%
        pos = ManagedPosition("X", "long", 1, entry, entry * 0.9, None, "ts", cs[-50].t,
                              initial_risk=entry * 0.1, meta={"setup": "reversal"})   # 1R = 10%，0.6R 浮盈
        r = s.on_bar("X", cs[-s.lookback_bars():], pos, cs[-1].t + s.bar_ms)
        self.assertIsInstance(r, StopUpdate)
        self.assertAlmostEqual(r.new_sl, entry * 1.001, places=6)

    def test_stop_update_only_favorable(self):
        from hlq.types import ManagedPosition
        cs = synth(1600, seed=3)
        s = TrendStructure("ts", {**self.CFG, "params": {**self.CFG["params"], "trail_after_r": 0.0}})
        px = cs[-1].c
        pos = ManagedPosition("X", "long", 1, px * 0.8, px * 0.75, None, "ts", cs[-200].t, initial_risk=px * 0.05,
                              meta={"setup": "reversal"})
        r = s.on_bar("X", cs[-s.lookback_bars():], pos, cs[-1].t + s.bar_ms)
        if isinstance(r, StopUpdate):
            self.assertGreater(r.new_sl, pos.sl)
            self.assertLess(r.new_sl, px)


if __name__ == "__main__":
    unittest.main()
