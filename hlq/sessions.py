"""美股交易时段（5×23 制，纽约时间，可在 settings.yaml 的 market_hours 中配置）。

默认时段（ET）：
  overnight : 21:00 – 次日 04:00   夜盘（周日 21:00 开始为周一交易日的第一个时段）
  pre       : 04:00 – 09:30        盘前
  regular   : 09:30 – 16:00        常规交易
  post      : 16:00 – 20:00        盘后
  break     : 20:00 – 21:00        每日休市 1 小时
  closed    : 周五 20:00 – 周日 21:00 周末休市
"extended" 是 pre + post 的合称。

注意：HIP-3 永续合约 7×24 可交易，但美股休市（break/closed）期间预言机价格不更新/由部署方内部定价，
跳空与操纵风险更高，默认不在这些时段开新仓（见 market_hours.allow_entries_in）。
"""
from __future__ import annotations

from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

DEFAULT_HOURS = {
    "overnight": ["21:00", "04:00"],
    "pre": ["04:00", "09:30"],
    "regular": ["09:30", "16:00"],
    "post": ["16:00", "20:00"],
    # 周交易窗口：周日 overnight 开盘 → 周五 post 收盘
    "week_open": "SUN 21:00",
    "week_close": "FRI 20:00",
}

_ALIASES = {
    "us_regular": {"regular"},
    "us_extended": {"pre", "regular", "post"},
    "extended": {"pre", "post"},
    "us_overnight": {"overnight"},
    "us_23x5": {"overnight", "pre", "regular", "post"},
    "all_open": {"overnight", "pre", "regular", "post"},
}

_hours = dict(DEFAULT_HOURS)
_DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def configure(market_hours: dict | None) -> None:
    """热加载 settings.market_hours 时调用。"""
    global _hours
    _hours = {**DEFAULT_HOURS, **(market_hours or {})}


def _t(s: str) -> dtime:
    hh, mm = s.split(":")
    return dtime(int(hh), int(mm))


def _week_minute(dt: datetime) -> int:
    return dt.weekday() * 1440 + dt.hour * 60 + dt.minute


def _parse_week_point(s: str) -> int:
    d, hm = s.split()
    t = _t(hm)
    return _DAYS[d.upper()] * 1440 + t.hour * 60 + t.minute


def _in_range(t: dtime, start: dtime, end: dtime) -> bool:
    if start <= end:
        return start <= t < end
    return t >= start or t < end      # 跨午夜


def in_week_window(dt: datetime) -> bool:
    """是否处于周交易窗口内（周日 21:00 → 周五 20:00）。"""
    m = _week_minute(dt)
    o, c = _parse_week_point(_hours["week_open"]), _parse_week_point(_hours["week_close"])
    if o <= c:
        return o <= m < c
    return m >= o or m < c


def session_at(ms: int) -> str:
    """返回 overnight / pre / regular / post / break / closed。"""
    dt = datetime.fromtimestamp(ms / 1000, tz=NY)
    if not in_week_window(dt):
        return "closed"
    t = dt.time()
    for name in ("regular", "pre", "post", "overnight"):
        s, e = _hours[name]
        if _in_range(t, _t(s), _t(e)):
            return name
    return "break"


def expand(sessions: list[str] | None) -> set[str]:
    out: set[str] = set()
    for s in sessions or []:
        out |= _ALIASES.get(s, {s})
    return out


def in_sessions(ms: int, sessions: list[str] | None) -> bool:
    """sessions 为空 = 不限制。支持别名 us_regular / us_extended / us_overnight / us_23x5 等。"""
    if not sessions:
        return True
    return session_at(ms) in expand(sessions)


def is_market_open(ms: int) -> bool:
    return session_at(ms) not in ("break", "closed")


def trading_day(ms: int) -> str:
    """所属交易日（夜盘 21:00 之后归属下一个交易日），返回 YYYY-MM-DD。"""
    dt = datetime.fromtimestamp(ms / 1000, tz=NY)
    o = _t(_hours["overnight"][0])
    if dt.time() >= o:
        dt = dt + timedelta(days=1)
    while dt.weekday() >= 5:
        dt = dt + timedelta(days=1)
    return dt.date().isoformat()
