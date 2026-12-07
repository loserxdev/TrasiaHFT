"""显示时区（默认新加坡时间 UTC+8，可在 settings.yaml 的 display_timezone 修改）。

注意：美股交易时段判定仍在 hlq/sessions.py 中按纽约时间计算（自动处理美国夏令时），
这里只负责"给人看"的时间格式：日志、账本、报告、控制 API。
  美股常规开盘 9:30 ET = 新加坡 22:30（冬令时，11 月初~3 月中）/ 21:30（夏令时）
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

DISPLAY_TZ_NAME = "Asia/Singapore"
DISPLAY_TZ = ZoneInfo(DISPLAY_TZ_NAME)
LABEL = "SGT"


def configure(tz_name: str | None) -> None:
    global DISPLAY_TZ, DISPLAY_TZ_NAME, LABEL
    if tz_name:
        DISPLAY_TZ = ZoneInfo(tz_name)
        DISPLAY_TZ_NAME = tz_name
        LABEL = "SGT" if tz_name == "Asia/Singapore" else tz_name


def fmt(ms: int | float | None, with_label: bool = False) -> str:
    if not ms:
        return "-"
    s = datetime.fromtimestamp(ms / 1000, tz=DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return f"{s} {LABEL}" if with_label else s


def now_str() -> str:
    return fmt(time.time() * 1000, True)


def to_local(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=DISPLAY_TZ)


class DisplayTZFormatter(logging.Formatter):
    """日志时间使用显示时区（新加坡时间）。"""

    def formatTime(self, record, datefmt=None):  # noqa: N802
        dt = datetime.fromtimestamp(record.created, tz=DISPLAY_TZ)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")
