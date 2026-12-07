"""策略基类（接口契约）。

单品种策略（Strategy）：引擎/回测在每根 K 线收盘后调用 on_bar()。
  - candles 只包含已收盘 K 线，candles[-1] 为最新收盘的一根；长度 >= warmup_bars() 才会调用。
  - pos 为该策略在此品种上的当前托管仓位（无则 None）。
  - 返回 Signal（开仓）/ ExitSignal（平仓）/ None。
  - 已有仓位时返回 Signal 会被忽略（不加仓、不反手；反手 = 先返回 ExitSignal）。
  - 止盈/止损/移动止损由执行层负责（交易所原生触发单 + 软件移动止损），策略只给价格。

配对策略（PairStrategy）：跨 DEX 价差套利，见 cross_dex_arb.py。
  - decide(spread_bps, open_dir, held_ms) 是纯函数，回测和实盘共用同一套规则。
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from ..market import INTERVAL_MS, Candle
from ..types import ExitSignal, ManagedPosition, Signal

NY = ZoneInfo("America/New_York")

# 交易时段统一由 hlq/sessions.py 定义（5×23 制，可配置）。
# sessions 配置可用：regular / pre / post / overnight / extended(=pre+post) /
#   us_regular / us_extended(=pre+regular+post) / us_overnight / us_23x5(全部开市时段)
from .. import sessions as _sessions  # noqa: E402


def ny_time(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=NY)


def in_sessions(ms: int, sessions: list[str] | None) -> bool:
    return _sessions.in_sessions(ms, sessions)


def trading_day(ms: int) -> str:
    """所属交易日（夜盘 21:00 ET 之后归属下一交易日）。"""
    return _sessions.trading_day(ms)


class Strategy:
    type: str = "base"

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.params: dict = cfg.get("params", {}) or {}
        self.interval: str = cfg.get("interval", "15m")
        self.sides: str = cfg.get("sides", "both")
        self.leverage: int = int(cfg.get("leverage", 3))
        self.sessions: list[str] | None = cfg.get("sessions")

    @property
    def bar_ms(self) -> int:
        return INTERVAL_MS[self.interval]

    def symbols(self, universe: list[str]) -> list[str]:
        s = self.cfg.get("symbols", "universe")
        return list(universe) if s == "universe" else list(s)

    def warmup_bars(self) -> int:
        return 50

    def allowed(self, side: str) -> bool:
        return self.sides == "both" or self.sides == side

    def session_ok(self, now_ms: int) -> bool:
        return in_sessions(now_ms, self.sessions)

    def on_bar(self, coin: str, candles: list[Candle], pos: ManagedPosition | None,
               now_ms: int) -> Signal | ExitSignal | None:
        raise NotImplementedError

    # 通用：最长持仓时间离场
    def time_exit(self, coin: str, pos: ManagedPosition | None, now_ms: int) -> ExitSignal | None:
        if pos and pos.max_hold_ms and now_ms - pos.opened_ms >= pos.max_hold_ms:
            return ExitSignal(coin, self.name, "max_hold")
        return None


class PairStrategy:
    type: str = "pair_base"

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg
        self.params: dict = cfg.get("params", {}) or {}
        self.interval: str = cfg.get("interval", "1m")
        self.leverage: int = int(cfg.get("leverage", 2))

    def symbols(self, universe: list[str]) -> list[str]:
        s = self.cfg.get("symbols", "universe")
        return list(universe) if s == "universe" else list(s)

    def decide(self, spread_bps: float, open_dir: int, held_ms: int) -> str | None:
        """纯函数。spread_bps = (pxA / pxB - 1) * 1e4。
        open_dir: 0 无仓；+1 = 已做多A做空B；-1 = 已做空A做多B。
        返回 "open_long_a" | "open_short_a" | "close" | None。"""
        raise NotImplementedError
