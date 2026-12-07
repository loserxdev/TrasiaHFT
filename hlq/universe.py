"""动态品种池：美股成交量 TOP N 的定时动态评估。

设计要点
1. 动态时间调度：按纽约时间所处时段决定评估频率
   - 美股常规盘中（9:30-16:00 ET）高频（默认 30 分钟）
   - 盘前盘后（4:00-9:30、16:00-20:00 ET）中频（默认 60 分钟）
   - 夜盘（21:00-04:00 ET，5×23 制新增）默认 120 分钟
   - 每日休市 1 小时（20:00-21:00 ET）/ 周末低频（默认 240 分钟）
   - 关键锚点强制评估（默认 09:00 盘前、09:35 开盘后、12:00、15:30 收盘前）
2. 排名指标：24h 成交额 与 N 日日线成交额 EMA 的加权混合，平滑单日异常放量。
3. 迟滞（防抖）：新品种需连续 confirm_count 次进入前 top_n 才入选；
   老品种需连续 confirm_count 次跌出 exit_rank 才移出，且入选后至少保留 min_hold_minutes。
4. 被移出的品种进入 exit_only：不再开新仓，但已有仓位继续由策略/止盈止损管理直至平仓。
5. 状态持久化到 state/universe.json，重启后保持连续；每次变更追加到 universe_history.jsonl。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import sessions
from .market import CandleStore, MarketData

log = logging.getLogger("hlq.universe")
NY = ZoneInfo("America/New_York")

DEFAULT_SCHEDULE = {
    "us_regular_minutes": 30,
    "us_extended_minutes": 60,
    "us_overnight_minutes": 120,
    "closed_minutes": 240,
    "anchors_et": ["09:00", "09:35", "12:00", "15:30"],
}
DEFAULT_RANKING = {"metric": "blend", "blend_weight_24h": 0.6, "ema_days": 5}
DEFAULT_HYST = {"exit_rank": 15, "confirm_count": 2, "min_hold_minutes": 240}


def session_of(ms: int) -> str:
    """5×23 时段归类：regular / extended(盘前盘后) / overnight / closed(每日休市1小时与周末)。"""
    s = sessions.session_at(ms)
    if s in ("pre", "post"):
        return "extended"
    if s in ("break", "closed"):
        return "closed"
    return s


@dataclass
class UniverseChange:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    active: list[str] = field(default_factory=list)
    ranking: list[tuple[str, float]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed)


class UniverseManager:
    def __init__(self, market: MarketData, ucfg: dict, state_dir: str | Path = "state",
                 candles: CandleStore | None = None):
        self.market = market
        self.candles = candles
        self.state_path = Path(state_dir) / "universe.json"
        self.history_path = Path(state_dir) / "universe_history.jsonl"
        self.update_config(ucfg)
        self.active: list[str] = []
        self.exit_only: set[str] = set()
        self.joined_ms: dict[str, int] = {}
        self.in_streak: dict[str, int] = {}    # 连续处于 top_n 的次数（候选）
        self.out_streak: dict[str, int] = {}   # 连续跌出 exit_rank 的次数
        self.last_eval_ms = 0
        self.last_anchor_key = ""
        self.last_ranking: list[tuple[str, float]] = []
        self._load()

    # ---------- 配置 ----------
    def update_config(self, ucfg: dict) -> None:
        """热加载时调用。"""
        self.cfg = ucfg
        self.top_n = int(ucfg.get("top_n", 10))
        self.schedule = {**DEFAULT_SCHEDULE, **(ucfg.get("schedule") or {})}
        self.ranking_cfg = {**DEFAULT_RANKING, **(ucfg.get("ranking") or {})}
        self.hyst = {**DEFAULT_HYST, **(ucfg.get("hysteresis") or {})}
        self.hyst["exit_rank"] = max(int(self.hyst["exit_rank"]), self.top_n)

    # ---------- 调度 ----------
    def interval_minutes(self, now_ms: int) -> float:
        s = session_of(now_ms)
        return float({"regular": self.schedule["us_regular_minutes"],
                      "extended": self.schedule["us_extended_minutes"],
                      "overnight": self.schedule["us_overnight_minutes"],
                      "closed": self.schedule["closed_minutes"]}[s])

    def _anchor_hit(self, now_ms: int) -> str | None:
        """当前时间刚越过某个锚点（且今天还没在该锚点评估过）时返回锚点键。"""
        dt = datetime.fromtimestamp(now_ms / 1000, tz=NY)
        if dt.weekday() >= 5:
            return None
        last_dt = datetime.fromtimestamp(self.last_eval_ms / 1000, tz=NY) if self.last_eval_ms else None
        for a in self.schedule.get("anchors_et") or []:
            try:
                hh, mm = (int(x) for x in a.split(":"))
            except ValueError:
                continue
            anchor = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            key = f"{dt.date()}-{a}"
            if dt >= anchor and (last_dt is None or last_dt < anchor) and key != self.last_anchor_key:
                return key
        return None

    def due(self, now_ms: int | None = None) -> str | None:
        """是否到了评估时间，返回触发原因（中文）或 None。"""
        now_ms = now_ms or int(time.time() * 1000)
        if not self.active:
            return "初始化"
        anchor = self._anchor_hit(now_ms)
        if anchor:
            return f"锚点 {anchor.split('-', 3)[-1]} ET"
        if now_ms - self.last_eval_ms >= self.interval_minutes(now_ms) * 60_000:
            return f"定时({session_of(now_ms)}, 每 {self.interval_minutes(now_ms):.0f} 分钟)"
        return None

    # ---------- 排名 ----------
    def _daily_ema_notional(self, coin: str) -> float | None:
        if not self.candles:
            return None
        n = int(self.ranking_cfg.get("ema_days", 5))
        try:
            cs = self.candles.get(coin, "1d", limit=n * 3)
        except Exception as e:  # noqa: BLE001
            log.debug("读取 %s 日线失败: %s", coin, e)
            return None
        vals = [c.v * c.c for c in cs if c.v > 0 and c.c > 0]
        if len(vals) < 2:
            return None
        k = 2 / (n + 1)
        e = vals[0]
        for v in vals[1:]:
            e = v * k + e * (1 - k)
        return e

    def rank(self) -> list[tuple[str, float]]:
        """按过滤条件 + 混合成交额指标排序，返回 [(coin, score)]。"""
        cands = self.market.select_universe({**self.cfg, "top_n": 10_000, "include": []}, force=True)
        w = float(self.ranking_cfg.get("blend_weight_24h", 0.6))
        use_blend = self.ranking_cfg.get("metric", "blend") == "blend"
        scored = []
        for coin in cands:
            a = self.market.assets.get(coin)
            if not a:
                continue
            score = a.day_vlm
            if use_blend:
                ema = self._daily_ema_notional(coin)
                if ema:
                    score = w * a.day_vlm + (1 - w) * ema
            scored.append((coin, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    # ---------- 评估 ----------
    def evaluate(self, now_ms: int | None = None, reason: str = "手动") -> UniverseChange:
        now_ms = now_ms or int(time.time() * 1000)
        anchor = self._anchor_hit(now_ms)   # 必须在更新 last_eval_ms 之前计算
        ranking = self.rank()
        if not ranking:
            log.warning("品种池评估：没有符合条件的品种（行情数据可能缺失），保持原品种池不变")
            return UniverseChange(active=list(self.active))
        rank_of = {c: i + 1 for i, (c, _) in enumerate(ranking)}
        confirm = int(self.hyst["confirm_count"])
        exit_rank = int(self.hyst["exit_rank"])
        min_hold_ms = float(self.hyst["min_hold_minutes"]) * 60_000
        top = [c for c, _ in ranking[: self.top_n]]
        change = UniverseChange(ranking=ranking[: exit_rank + 5])

        if not self.active:
            # 冷启动：直接取前 top_n
            self.active = list(top)
            for c in top:
                self.joined_ms[c] = now_ms
            change.added = list(top)
        else:
            # 候选进入
            for c in top:
                if c in self.active:
                    self.in_streak.pop(c, None)
                    continue
                self.in_streak[c] = self.in_streak.get(c, 0) + 1
            for c in list(self.in_streak):
                if c not in top:
                    self.in_streak.pop(c)
            # 移出判断
            for c in list(self.active):
                r = rank_of.get(c, 10**9)
                if r > exit_rank:
                    self.out_streak[c] = self.out_streak.get(c, 0) + 1
                else:
                    self.out_streak.pop(c, None)
                held = now_ms - self.joined_ms.get(c, 0)
                if self.out_streak.get(c, 0) >= confirm and held >= min_hold_ms:
                    self.active.remove(c)
                    self.out_streak.pop(c, None)
                    self.exit_only.add(c)
                    change.removed.append(c)
            # 加入：满足确认次数，按排名优先，名额不足时替换排名最差且已过最短保留期、排名 > top_n 的老品种
            for c in sorted(self.in_streak, key=lambda x: rank_of.get(x, 10**9)):
                if self.in_streak[c] < confirm:
                    continue
                if len(self.active) >= self.top_n:
                    worst = max(
                        (x for x in self.active
                         if rank_of.get(x, 10**9) > self.top_n and now_ms - self.joined_ms.get(x, 0) >= min_hold_ms),
                        key=lambda x: rank_of.get(x, 10**9), default=None)
                    if worst is None or rank_of.get(worst, 10**9) <= rank_of[c]:
                        continue
                    self.active.remove(worst)
                    self.exit_only.add(worst)
                    change.removed.append(worst)
                self.active.append(c)
                self.joined_ms[c] = now_ms
                self.exit_only.discard(c)
                self.in_streak.pop(c, None)
                change.added.append(c)

        # 强制包含（主观）
        for inc in self.cfg.get("include", []) or []:
            if inc in self.market.assets and inc not in self.active:
                self.active.append(inc)
                self.joined_ms.setdefault(inc, now_ms)
                change.added.append(inc)

        self.active.sort(key=lambda x: rank_of.get(x, 10**9))
        change.active = list(self.active)
        self.last_ranking = ranking
        self.last_eval_ms = now_ms
        if anchor:
            self.last_anchor_key = anchor
        self._save()
        if change.changed:
            log.info("品种池更新[%s]：新增 %s，移出 %s（移出品种仅允许平仓）→ 当前 %s",
                     reason, change.added or "-", change.removed or "-", change.active)
            self._append_history(now_ms, reason, change)
        else:
            log.info("品种池评估[%s]：无变化，当前 %s", reason, change.active)
        return change

    def maybe_evaluate(self, now_ms: int | None = None) -> UniverseChange | None:
        reason = self.due(now_ms)
        if reason:
            return self.evaluate(now_ms, reason)
        return None

    # ---------- 查询 ----------
    def can_open(self, coin: str) -> bool:
        """是否允许在该品种上开新仓。"""
        return coin in self.active

    def release_exit_only(self, coins_with_positions: set[str]) -> None:
        """已无仓位的 exit_only 品种可以彻底移除。"""
        self.exit_only &= set(coins_with_positions)

    def snapshot(self) -> dict:
        now = int(time.time() * 1000)
        return {
            "当前品种池": self.active,
            "仅平仓品种": sorted(self.exit_only),
            "上次评估": datetime.fromtimestamp(self.last_eval_ms / 1000, tz=NY).isoformat() if self.last_eval_ms else None,
            "当前时段": sessions.session_at(now),
            "调度类别": session_of(now),
            "评估间隔分钟": self.interval_minutes(now),
            "候选确认进度": self.in_streak,
            "移出确认进度": self.out_streak,
            "排名": [(c, round(s)) for c, s in self.last_ranking[:20]],
        }

    # ---------- 持久化 ----------
    def _save(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "active": self.active, "exit_only": sorted(self.exit_only), "joined_ms": self.joined_ms,
                "in_streak": self.in_streak, "out_streak": self.out_streak,
                "last_eval_ms": self.last_eval_ms, "last_anchor_key": self.last_anchor_key,
                "last_ranking": [[c, s] for c, s in self.last_ranking[:40]],
            }, ensure_ascii=False, indent=1))
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.error("保存品种池状态失败: %s", e)

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text())
            self.active = list(d.get("active", []))
            self.exit_only = set(d.get("exit_only", []))
            self.joined_ms = {k: int(v) for k, v in d.get("joined_ms", {}).items()}
            self.in_streak = d.get("in_streak", {})
            self.out_streak = d.get("out_streak", {})
            self.last_eval_ms = int(d.get("last_eval_ms", 0))
            self.last_anchor_key = d.get("last_anchor_key", "")
            self.last_ranking = [(c, float(s)) for c, s in d.get("last_ranking", [])]
            log.info("已恢复品种池状态：%s", self.active)
        except (OSError, ValueError) as e:
            log.error("品种池状态文件损坏，将重新评估: %s", e)

    def _append_history(self, now_ms: int, reason: str, ch: UniverseChange) -> None:
        try:
            with open(self.history_path, "a") as f:
                f.write(json.dumps({"ts": now_ms, "reason": reason, "added": ch.added,
                                    "removed": ch.removed, "active": ch.active}, ensure_ascii=False) + "\n")
        except OSError as e:
            log.error("写入品种池历史失败: %s", e)
