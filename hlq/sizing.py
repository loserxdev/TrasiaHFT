"""动态仓位与杠杆（DynamicSizer）。

每个信号开仓前计算两件事：
1) 风险系数 risk_x（乘到档位的 risk_per_trade_pct 上），由四个可解释的因子相乘后限制在 [min_x, max_x]：
   - 波动率目标：日 ATR% 高于目标 → 降低风险；低于目标 → 适度提高（vol_target_daily_pct）
   - 信号强度：超买超卖越极端 → 系数越高；逆势反转单（reversal）打折
   - 回撤节流：账户距峰值回撤越大、连续亏损越多 → 系数越低（亏损时自动降风险）
   - 集中度：同方向持仓越多（美股高度相关）→ 系数越低
2) 杠杆 leverage：不预设固定倍数，按"本笔需要的名义 ÷ 每个仓位分到的保证金"动态计算，
   再受 档位上限 / 品种上限 / 止损必须先于强平（RiskManager 逐级降杠杆）约束。
   止损越窄 → 名义越大 → 杠杆越高；止损越宽 → 杠杆越低。

所有参数在 profiles.yaml 的 dynamic 节配置；任一输入缺失时该因子取 1（中性），不会放大风险。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .types import ExchangePosition, Signal

DEFAULTS = {
    "enabled": True,
    "min_x": 0.25,
    "max_x": 1.5,
    "vol_target_daily_pct": 3.0,      # 日 ATR 目标 3%
    "vol_x_range": [0.5, 1.3],
    "signal_x_range": [0.8, 1.3],
    "reversal_x": 0.75,               # 逆势反转单风险打折
    "dd_steps": [[5, 0.7], [10, 0.5], [15, 0.25]],   # 回撤 ≥5% ×0.7，≥10% ×0.5，≥15% ×0.25
    "loss_streak_steps": [[3, 0.75], [5, 0.5]],      # 连亏 ≥3 笔 ×0.75，≥5 笔 ×0.5
    "same_side_steps": [[3, 0.8], [5, 0.6]],         # 同方向已有 ≥3 个仓位 ×0.8，≥5 个 ×0.6
    "margin_slots": None,             # 保证金分成几份；None = 档位 max_positions
    "lev_headroom": 1.25,             # 计算所需杠杆时留 25% 余量
}


@dataclass
class SizingDecision:
    risk_x: float
    leverage: int
    factors: dict = field(default_factory=dict)

    def describe(self) -> str:
        f = "，".join(f"{k}×{v:.2f}" for k, v in self.factors.items() if abs(v - 1) > 1e-6) or "各因子中性"
        return f"风险系数 {self.risk_x:.2f}（{f}），动态杠杆 {self.leverage}x"


def _step(value: float, steps: list) -> float:
    x = 1.0
    for thr, mult in sorted(steps or [], key=lambda s: s[0]):
        if value >= thr:
            x = float(mult)
    return x


class DynamicSizer:
    def __init__(self, cfg: dict | None = None):
        self.cfg = {**DEFAULTS, **(cfg or {})}

    # ---------- 因子 ----------
    def vol_factor(self, sig: Signal) -> float:
        atr = (sig.meta or {}).get("daily_atr")
        if not atr or sig.entry <= 0:
            return 1.0
        atr_pct = atr / sig.entry * 100
        lo, hi = self.cfg["vol_x_range"]
        return min(hi, max(lo, float(self.cfg["vol_target_daily_pct"]) / atr_pct)) if atr_pct > 0 else 1.0

    def signal_factor(self, sig: Signal) -> float:
        m = sig.meta or {}
        lo, hi = self.cfg["signal_x_range"]
        x = 1.0
        p = m.get("obos_pct")
        if p is not None:
            # 超卖做多 / 超买做空：越接近 0 或 1 越极端 → 系数越高（线性映射到区间）
            ext = (1 - float(p)) if sig.side == "short" else float(p)   # 0 = 最极端
            x = hi - (hi - lo) * min(1.0, ext / 0.2)
        if m.get("setup") == "reversal":
            x *= float(self.cfg["reversal_x"])
        return x

    def drawdown_factor(self, dd_pct: float | None, loss_streak: int | None) -> tuple[float, float]:
        d = _step(dd_pct or 0.0, self.cfg["dd_steps"])
        s = _step(loss_streak or 0, self.cfg["loss_streak_steps"])
        return d, s

    def concentration_factor(self, side: str, positions: dict[str, ExchangePosition]) -> float:
        n = sum(1 for p in (positions or {}).values() if (p.szi > 0) == (side == "long") and p.szi != 0)
        return _step(n, self.cfg["same_side_steps"])

    # ---------- 决策 ----------
    def decide(self, sig: Signal, equity: float, risk_pct: float, max_positions: int, profile_max_lev: int,
               asset_max_lev: int, positions: dict[str, ExchangePosition], dd_pct: float | None = None,
               loss_streak: int | None = None) -> SizingDecision:
        if not self.cfg.get("enabled", True):
            return SizingDecision(1.0, max(1, min(profile_max_lev, asset_max_lev)), {})
        fv = self.vol_factor(sig)
        fs = self.signal_factor(sig)
        fd, fl = self.drawdown_factor(dd_pct, loss_streak)
        fc = self.concentration_factor(sig.side, positions)
        raw = fv * fs * fd * fl * fc
        risk_x = min(float(self.cfg["max_x"]), max(float(self.cfg["min_x"]), raw))
        factors = {"波动率": fv, "信号强度": fs, "回撤": fd, "连亏": fl, "同向集中": fc}

        # 动态杠杆：本笔名义 / 每个仓位分到的保证金
        lev = 1
        rpu = float((sig.meta or {}).get("risk_per_unit_net") or abs(sig.entry - sig.sl))
        if equity > 0 and rpu > 0 and sig.entry > 0:
            size = equity * risk_pct / 100 * risk_x / rpu
            notional = size * sig.entry
            slots = int(self.cfg.get("margin_slots") or max_positions or 1)
            margin_per_slot = equity / max(slots, 1)
            need = notional / margin_per_slot * float(self.cfg["lev_headroom"])
            lev = max(1, math.ceil(need))
        lev = int(min(lev, max(1, profile_max_lev), max(1, asset_max_lev)))
        return SizingDecision(risk_x, lev, factors)


def drawdown_stats(trades: list[dict], equity_now: float) -> tuple[float, int]:
    """由账本已平仓交易估算 (距峰值回撤%, 当前连亏笔数)。"""
    if not trades:
        return 0.0, 0
    rows = sorted(trades, key=lambda t: t.get("closed_utc", ""))
    total = sum(t["net_pnl"] for t in rows)
    start = equity_now - total
    eq, peak = start, start
    for t in rows:
        eq += t["net_pnl"]
        peak = max(peak, eq)
    dd = (peak - equity_now) / peak * 100 if peak > 0 else 0.0
    streak = 0
    for t in reversed(rows):
        if t["net_pnl"] < 0:
            streak += 1
        else:
            break
    return max(0.0, dd), streak
