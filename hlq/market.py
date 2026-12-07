"""行情：Info 接口封装、HIP-3 资产元数据、美股 TOP N 选品、K 线本地缓存。"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

log = logging.getLogger("hlq.market")

INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "8h": 28_800_000, "12h": 43_200_000,
    "1d": 86_400_000, "3d": 259_200_000, "1w": 604_800_000,
}


class InfoClient:
    """POST /info，带重试与简单限速（Info 请求权重 2~20，IP 上限 1200/分钟）。"""

    def __init__(self, api_url: str, timeout: float = 15, min_interval: float = 0.06):
        self.url = api_url.rstrip("/") + "/info"
        self.s = requests.Session()
        self.timeout = timeout
        self.min_interval = min_interval
        self._last = 0.0
        self._lock = threading.Lock()

    def post(self, body: dict, retries: int = 4):
        for attempt in range(retries):
            with self._lock:
                wait = self.min_interval - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
            try:
                r = self.s.post(self.url, json=body, timeout=self.timeout)
                if r.status_code == 429:
                    time.sleep(2 ** attempt)
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise
                log.warning("info %s 失败(%s)，重试", body.get("type"), e)
                time.sleep(1 + attempt)


@dataclass
class AssetInfo:
    coin: str            # 例如 xyz:NVDA
    dex: str             # xyz
    dex_index: int       # perpDexs 中的序号
    index: int           # 在该 dex meta.universe 中的序号
    sz_decimals: int
    max_leverage: int
    only_isolated: bool
    collateral: int
    mark: float = 0.0
    mid: float = 0.0
    oracle: float = 0.0
    day_vlm: float = 0.0
    funding: float = 0.0
    open_interest: float = 0.0
    impact_bid: float = 0.0
    impact_ask: float = 0.0
    category: str | None = None
    growth_mode: bool = False          # HIP-3 growth mode：全部费用降低 ≥90%
    deployer_fee_scale: float = 0.0    # 部署方额外费用比例（1.0 = 再收 100%）

    @property
    def asset_id(self) -> int:
        """Asset IDs: builder-deployed perps = 100000 + dex_index*10000 + index。"""
        if self.dex_index == 0:
            return self.index
        return 100000 + self.dex_index * 10000 + self.index

    @property
    def ticker(self) -> str:
        return self.coin.split(":", 1)[-1]

    @property
    def px(self) -> float:
        return self.mid or self.mark


@dataclass
class Candle:
    t: int
    o: float
    h: float
    l: float
    c: float
    v: float


class MarketData:
    def __init__(self, info: InfoClient):
        self.info = info
        self.assets: dict[str, AssetInfo] = {}
        self.dex_names: list[str] = []
        self.categories: dict[str, str] = {}
        self.live_mids: dict[str, float] = {}     # WebSocket 实时价覆盖
        self.live_ts: dict[str, float] = {}
        self.last_refresh = 0.0
        self._universe_cache: tuple[float, list[str]] = (0, [])
        self.lock = threading.RLock()

    # ---------- 元数据 / 资产上下文 ----------
    def refresh(self, dexs: list[str] | None = None) -> None:
        perp_dexs = self.info.post({"type": "perpDexs"})
        names = [d["name"] if d else "" for d in perp_dexs]
        try:
            self.categories = dict(self.info.post({"type": "perpCategories"}))
        except Exception as e:  # noqa: BLE001
            log.warning("perpCategories 获取失败: %s", e)
        targets = dexs if dexs is not None else [n for n in names if n]
        new: dict[str, AssetInfo] = {}
        for dex in targets:
            if dex not in names:
                log.warning("dex %s 不存在", dex)
                continue
            di = names.index(dex)
            meta, ctxs = self.info.post({"type": "metaAndAssetCtxs", "dex": dex})
            coll = meta.get("collateralToken", 0)
            for i, (u, c) in enumerate(zip(meta["universe"], ctxs)):
                if u.get("isDelisted"):
                    continue
                ib, ia = (c.get("impactPxs") or [0, 0])[:2] if c.get("impactPxs") else (0, 0)
                new[u["name"]] = AssetInfo(
                    coin=u["name"], dex=dex, dex_index=di, index=i,
                    sz_decimals=u["szDecimals"], max_leverage=u["maxLeverage"],
                    only_isolated=bool(u.get("onlyIsolated")) or u.get("marginMode") in ("noCross", "strictIsolated"),
                    collateral=coll,
                    mark=float(c.get("markPx") or 0), mid=float(c.get("midPx") or c.get("markPx") or 0),
                    oracle=float(c.get("oraclePx") or 0), day_vlm=float(c.get("dayNtlVlm") or 0),
                    funding=float(c.get("funding") or 0), open_interest=float(c.get("openInterest") or 0),
                    impact_bid=float(ib or 0), impact_ask=float(ia or 0),
                    category=self.categories.get(u["name"]),
                    growth_mode=u.get("growthMode") == "enabled",
                    deployer_fee_scale=float(u.get("deployerFeeScale") or 0) if di else 0.0,
                )
        with self.lock:
            self.assets.update(new)
            self.dex_names = names
            self.last_refresh = time.time()

    def asset(self, coin: str) -> AssetInfo:
        a = self.assets.get(coin)
        if not a:
            raise KeyError(f"未知品种 {coin}（先 refresh 对应 dex）")
        return a

    live_max_age = 30.0   # 盘后/夜盘 allMids 推送间隔可达 7~12 秒

    def price(self, coin: str) -> float:
        """优先 WebSocket 实时价（live_max_age 秒内），否则用最近一次 REST 的 mid。"""
        ts = self.live_ts.get(coin, 0)
        if time.time() - ts < self.live_max_age and coin in self.live_mids:
            return self.live_mids[coin]
        return self.asset(coin).px

    def on_mids(self, mids: dict[str, str]) -> None:
        now = time.time()
        with self.lock:
            for k, v in mids.items():
                try:
                    self.live_mids[k] = float(v)
                    self.live_ts[k] = now
                except (TypeError, ValueError):
                    pass

    # ---------- 选品 ----------
    def select_universe(self, ucfg: dict, force: bool = False) -> list[str]:
        ttl = float(ucfg.get("refresh_minutes", 30)) * 60
        ts, cached = self._universe_cache
        if cached and not force and time.time() - ts < ttl:
            return cached
        cats = set(ucfg.get("categories", ["stocks"]))
        dexs = set(ucfg.get("dexs", ["xyz"]))
        allowed_coll = set(ucfg.get("allowed_collateral", [0]))
        excl = {x.upper() for x in ucfg.get("exclude", [])}
        min_vlm = float(ucfg.get("min_day_ntl_vlm", 0))
        cands = [
            a for a in self.assets.values()
            if a.dex in dexs and a.collateral in allowed_coll and (a.category in cats)
            and a.ticker.upper() not in excl and a.day_vlm >= min_vlm
        ]
        cands.sort(key=lambda a: a.day_vlm, reverse=True)
        out: list[str] = []
        seen: set[str] = set()
        for a in cands:
            if ucfg.get("dedupe_by_ticker", True):
                if a.ticker in seen:
                    continue
                seen.add(a.ticker)
            out.append(a.coin)
            if len(out) >= int(ucfg.get("top_n", 10)):
                break
        for inc in ucfg.get("include", []) or []:
            if inc in self.assets and inc not in out:
                out.append(inc)
        self._universe_cache = (time.time(), out)
        return out

    def same_ticker(self, ticker: str, dexs: list[str]) -> list[AssetInfo]:
        return [a for a in self.assets.values() if a.ticker == ticker and a.dex in dexs]


class CandleStore:
    """K 线本地 SQLite 缓存。

    官方 candleSnapshot 只提供最近 5000 根，所以持续运行 `collect` / 引擎时会把新 K 线不断合并入库，
    历史越跑越长；回测直接从库里读。
    """

    def __init__(self, info: InfoClient, db_path: str | Path):
        self.info = info
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS candles(coin TEXT, iv TEXT, t INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL,"
            " PRIMARY KEY(coin, iv, t))"
        )
        self.db.commit()

    def _fetch(self, coin: str, iv: str, start: int, end: int) -> list[Candle]:
        raw = self.info.post({"type": "candleSnapshot",
                              "req": {"coin": coin, "interval": iv, "startTime": start, "endTime": end}})
        return [Candle(int(x["t"]), float(x["o"]), float(x["h"]), float(x["l"]), float(x["c"]), float(x["v"]))
                for x in raw or []]

    def _upsert(self, coin: str, iv: str, cs: list[Candle]) -> None:
        with self.lock:
            self.db.executemany(
                "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?,?)",
                [(coin, iv, c.t, c.o, c.h, c.l, c.c, c.v) for c in cs],
            )
            self.db.commit()

    def last_t(self, coin: str, iv: str) -> int | None:
        with self.lock:
            r = self.db.execute("SELECT MAX(t) FROM candles WHERE coin=? AND iv=?", (coin, iv)).fetchone()
        return r[0] if r and r[0] is not None else None

    def sync(self, coin: str, iv: str, lookback_bars: int = 5000) -> int:
        """把最新 K 线增量写入库，返回写入根数。"""
        step = INTERVAL_MS[iv]
        now = int(time.time() * 1000)
        last = self.last_t(coin, iv)
        start = last if last is not None else now - lookback_bars * step
        total = 0
        # 分段拉取（单次最多 5000 根）
        while start < now:
            end = min(now, start + 5000 * step)
            cs = self._fetch(coin, iv, start, end)
            if cs:
                self._upsert(coin, iv, cs)
                total += len(cs)
            start = end
        return total

    def get(self, coin: str, iv: str, start: int | None = None, end: int | None = None,
            limit: int | None = None, closed_only: bool = True) -> list[Candle]:
        q = "SELECT t,o,h,l,c,v FROM candles WHERE coin=? AND iv=?"
        args: list = [coin, iv]
        if start is not None:
            q += " AND t>=?"
            args.append(start)
        if end is not None:
            q += " AND t<=?"
            args.append(end)
        if closed_only:
            q += " AND t+?<=?"
            args += [INTERVAL_MS[iv], int(time.time() * 1000)]
        q += " ORDER BY t DESC"
        if limit:
            q += f" LIMIT {int(limit)}"
        with self.lock:
            rows = self.db.execute(q, args).fetchall()
        return [Candle(*r) for r in reversed(rows)]

    def coverage(self) -> list[tuple]:
        with self.lock:
            return self.db.execute(
                "SELECT coin, iv, COUNT(*), MIN(t), MAX(t) FROM candles GROUP BY coin, iv ORDER BY coin, iv"
            ).fetchall()
