"""动态仓位/杠杆测试。"""
import unittest

from hlq.sizing import DynamicSizer, drawdown_stats
from hlq.types import ExchangePosition, Signal


def sig(sl_pct=4.0, obos=0.05, setup="pullback", atr_pct=3.0, side="long"):
    e = 100.0
    sl = e * (1 - sl_pct / 100) if side == "long" else e * (1 + sl_pct / 100)
    return Signal("X", side, e, sl, None, "t", meta={"daily_atr": e * atr_pct / 100, "obos_pct": obos, "setup": setup})


class TestSizing(unittest.TestCase):
    def setUp(self):
        self.d = DynamicSizer({"max_x": 1.5, "min_x": 0.25, "vol_target_daily_pct": 3.0})

    def dec(self, s, **kw):
        args = dict(equity=10000, risk_pct=1.0, max_positions=8, profile_max_lev=20, asset_max_lev=10,
                    positions={}, dd_pct=0, loss_streak=0)
        args.update(kw)
        return self.d.decide(s, **args)

    def test_tighter_stop_higher_leverage(self):
        self.assertGreater(self.dec(sig(sl_pct=1.5)).leverage, self.dec(sig(sl_pct=8)).leverage)

    def test_leverage_capped(self):
        self.assertLessEqual(self.dec(sig(sl_pct=0.3)).leverage, 10)
        self.assertLessEqual(self.dec(sig(sl_pct=0.3), profile_max_lev=3).leverage, 3)
        self.assertGreaterEqual(self.dec(sig(sl_pct=30)).leverage, 1)

    def test_high_vol_reduces_risk(self):
        self.assertLess(self.dec(sig(atr_pct=6)).risk_x, self.dec(sig(atr_pct=2)).risk_x)

    def test_extreme_signal_increases_risk(self):
        self.assertGreater(self.dec(sig(obos=0.0)).risk_x, self.dec(sig(obos=0.19)).risk_x)
        # 做空看超买：obos 越接近 1 越极端
        self.assertGreater(self.dec(sig(obos=1.0, side="short")).risk_x, self.dec(sig(obos=0.81, side="short")).risk_x)

    def test_drawdown_streak_reversal_concentration_reduce(self):
        base = self.dec(sig()).risk_x
        self.assertLess(self.dec(sig(), dd_pct=12).risk_x, base)
        self.assertLess(self.dec(sig(), loss_streak=5).risk_x, base)
        self.assertLess(self.dec(sig(setup="reversal")).risk_x, base)
        pos = {f"c{i}": ExchangePosition(f"c{i}", 1.0, 1.0) for i in range(5)}
        self.assertLess(self.dec(sig(), positions=pos).risk_x, base)
        # 反方向持仓不算集中
        self.assertAlmostEqual(self.dec(sig(side="short", obos=0.95), positions=pos).factors["同向集中"], 1.0)

    def test_bounds_and_missing_inputs_neutral(self):
        x = self.dec(sig(setup="reversal"), dd_pct=50, loss_streak=10).risk_x
        self.assertGreaterEqual(x, 0.25)
        s = Signal("X", "long", 100, 95, None, "t")       # 无 meta：各因子中性
        self.assertAlmostEqual(self.dec(s).risk_x, 1.0)

    def test_drawdown_stats(self):
        tr = [{"closed_utc": f"2026-12-0{i}", "net_pnl": v} for i, v in enumerate([100, -50, -30, -20], 1)]
        dd, streak = drawdown_stats(tr, 10000)
        self.assertEqual(streak, 3)
        self.assertAlmostEqual(dd, 100 / 10100 * 100, places=3)


if __name__ == "__main__":
    unittest.main()
