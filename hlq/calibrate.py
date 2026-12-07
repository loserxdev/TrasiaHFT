"""参数校准：样本内搜索 → 邻域稳健性 → 样本外检验 → 显著性 → 写入 config/calibrated/<策略>.yaml

流程
1. 数据：对每个品种取 K 线，按时间切成 样本内(train_frac) / 样本外(其余)。
2. 网格搜索：策略配置里的 calibration.grid（或默认网格）每个组合在所有品种上回测，交易按开仓时间归入样本内/外。
   收益统一换算成 R 倍数（单笔净盈亏 / 单笔风险预算），多个品种的交易合并（pooled）统计——单个品种交易太少，
   合并后才有统计意义。
3. 稳健性：组合得分 = 该组合及其网格相邻组合样本内得分的平均（避免选到孤立的"尖峰"参数）。
   得分 = 平均R × √笔数（类 t 统计量），笔数不足 min_train_trades 记为无效。
4. 样本外：只对选中的那一组参数看样本外表现：笔数、平均R、t 统计量、单侧 p 值、bootstrap p 值。
5. 启用规则（按风险档位 profiles.yaml 的 calibration 阈值）：样本外笔数 ≥ min_oos_trades、平均R > 0、
   p ≤ max_p_value 才对该档位启用；否则该档位账户自动不运行此策略（config.py 加载时过滤）。
"""
from __future__ import annotations

import itertools
import json
import logging
import math
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml

from .config import ROOT
from .market import Candle, CandleStore, InfoClient, MarketData

log = logging.getLogger("hlq.calibrate")

DEFAULT_GRIDS = {
    "trend_structure": {
        "os_pct": [0.05, 0.10, 0.15],
        "near_line_atr": [0.5, 1.0, 1.5],
        "stop_buffer_atr": [0.25, 0.5, 1.0],
        "trail_after_r": [1.0, 2.0],
    },
    "trend_ema": {"fast": [10, 20, 30], "slow": [50, 100], "sl_atr": [2.0, 3.0], "tp_atr": [4.0, 6.0]},
    "mean_revert": {"bb_std": [2.0, 2.5], "rsi_low": [20, 30], "sl_atr": [1.5, 2.5]},
}


# ------------------------------------------------------------------ 子进程任务
def _bt_task(args):
    """单个 (参数组合, 品种) 回测，返回交易的 (opened_ms, R倍数)。在子进程执行。"""
    sname, scfg, coin, candles, costs, risk, capital, lev, fee = args
    logging.disable(logging.WARNING)
    from .backtest import run_backtest
    from .strategies import build_strategy
    strat = build_strategy(sname, scfg)
    r = run_backtest(strat, coin, candles, costs, risk, capital, asset_max_leverage=lev, fee_rate=fee)
    budget = capital * float(risk.get("risk_per_trade_pct", 0.5)) / 100
    trades = [(t.opened_ms, t.pnl / budget, t.side) for t in r.round_trips()] if budget > 0 else []
    return coin, trades


# ------------------------------------------------------------------ 统计
def _stats(rs: list[float]) -> dict:
    n = len(rs)
    if n == 0:
        return {"n": 0, "mean_r": 0.0, "t": 0.0, "p": 1.0, "win_rate": 0.0, "sum_r": 0.0}
    m = sum(rs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in rs) / (n - 1)) if n > 1 else 0.0
    t = m / (sd / math.sqrt(n)) if sd > 0 else (float("inf") if m > 0 else 0.0)
    p = 0.5 * math.erfc(t / math.sqrt(2)) if math.isfinite(t) else (0.0 if m > 0 else 1.0)  # 单侧 H1: 均值>0
    return {"n": n, "mean_r": m, "t": t, "p": p, "win_rate": sum(1 for x in rs if x > 0) / n, "sum_r": sum(rs)}


def _bootstrap_p(rs: list[float], iters: int = 5000, seed: int = 42) -> float:
    """bootstrap：重采样均值 ≤ 0 的比例（单侧）。"""
    if len(rs) < 5:
        return 1.0
    rnd = random.Random(seed)
    n = len(rs)
    hits = sum(1 for _ in range(iters) if sum(rnd.choice(rs) for _ in range(n)) <= 0)
    return hits / iters


def _score(st: dict, min_n: int) -> float:
    if st["n"] < min_n:
        return float("-inf")
    return st["mean_r"] * math.sqrt(st["n"])


# ------------------------------------------------------------------ 主流程
def calibrate(cfg_store, strategy: str, coins: list[str], interval: str | None = None, days: float = 400,
              train_frac: float = 0.6, grid: dict | None = None, account: str | None = None,
              workers: int | None = None, min_train_trades: int = 20, out_dir: Path | None = None) -> dict:
    scfg0 = dict(cfg_store.strategies.get(strategy) or {})
    if not scfg0:
        raise ValueError(f"找不到策略 {strategy}")
    if interval:
        scfg0["interval"] = interval
    iv = scfg0.get("interval", "4h")
    grid = grid or (scfg0.get("calibration") or {}).get("grid") or DEFAULT_GRIDS.get(scfg0["type"])
    if not grid:
        raise ValueError(f"策略类型 {scfg0['type']} 没有默认参数网格，请在 strategies.yaml 的 calibration.grid 中配置")

    # 风控：用指定账户（默认第一个中性档账户）的风险参数；R 倍数与仓位大小无关
    accs = cfg_store.accounts(include_disabled=True)
    acc = next((a for a in accs if a.name == account), None) or \
        next((a for a in accs if a.profile == "neutral"), None) or (accs[0] if accs else None)
    from dataclasses import asdict
    risk = asdict(acc.risk) if acc else {"risk_per_trade_pct": 0.5, "max_leverage": 5}
    capital = 10000.0
    costs = dict(cfg_store.costs)

    info = InfoClient(cfg_store.api_url("mainnet"))
    store = CandleStore(info, ROOT / "state" / "candles.db")
    md = MarketData(info)
    md.refresh(sorted({c.split(":", 1)[0] for c in coins}))
    from .fees import FeeModel
    fm = FeeModel.from_costs(costs)

    data: dict[str, list[Candle]] = {}
    split_t: dict[str, int] = {}
    from .backtest import fetch_candles_for_backtest
    for coin in coins:
        cs = fetch_candles_for_backtest(store, coin, iv, days)
        if len(cs) < 200:
            print(f"  [跳过] {coin} K 线不足（{len(cs)} 根）")
            continue
        data[coin] = cs
        split_t[coin] = cs[int(len(cs) * train_frac)].t
    if not data:
        raise RuntimeError("没有可用数据")

    keys = list(grid)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*(grid[k] for k in keys))]
    print(f"\n== 校准 {strategy}（{iv}）：{len(combos)} 组参数 × {len(data)} 个品种，样本内 {train_frac:.0%} / 样本外 {1 - train_frac:.0%} ==")

    tasks, index = [], []
    for ci, combo in enumerate(combos):
        cfg = json.loads(json.dumps(scfg0))
        cfg.setdefault("params", {}).update(combo)
        for coin, cs in data.items():
            a = md.assets.get(coin)
            tasks.append((strategy, cfg, coin, cs, costs, risk, capital,
                          a.max_leverage if a else None, fm.taker_rate(a) if a else None))
            index.append(ci)
    t0 = time.time()
    results: list[tuple[int, str, list]] = []
    with ProcessPoolExecutor(max_workers=workers or max(1, (os.cpu_count() or 2) - 1)) as ex:
        for k, (coin, trades) in enumerate(ex.map(_bt_task, tasks, chunksize=1)):
            results.append((index[k], coin, trades))
            if (k + 1) % max(1, len(tasks) // 10) == 0:
                print(f"  进度 {k + 1}/{len(tasks)}（{time.time() - t0:.0f}s）")

    train_r: dict[int, list[float]] = {i: [] for i in range(len(combos))}
    test_r: dict[int, list[float]] = {i: [] for i in range(len(combos))}
    per_coin_test: dict[int, dict[str, list[float]]] = {i: {} for i in range(len(combos))}
    for ci, coin, trades in results:
        for opened, r, _side in trades:
            if opened < split_t[coin]:
                train_r[ci].append(r)
            else:
                test_r[ci].append(r)
                per_coin_test[ci].setdefault(coin, []).append(r)

    train_stats = {i: _stats(train_r[i]) for i in train_r}
    raw = {i: _score(train_stats[i], min_train_trades) for i in train_stats}

    # 邻域稳健得分
    pos_of = {i: tuple(grid[k].index(combos[i][k]) for k in keys) for i in range(len(combos))}
    by_pos = {v: k for k, v in pos_of.items()}

    def neighbors(i):
        p = pos_of[i]
        out = [i]
        for d in range(len(keys)):
            for step in (-1, 1):
                q = list(p)
                q[d] += step
                if tuple(q) in by_pos:
                    out.append(by_pos[tuple(q)])
        return out

    robust = {}
    for i in range(len(combos)):
        vals = [raw[j] for j in neighbors(i)]
        robust[i] = sum(vals) / len(vals) if all(math.isfinite(v) for v in vals) else float("-inf")
    ranked = sorted(range(len(combos)), key=lambda i: robust[i], reverse=True)
    best = ranked[0]
    if not math.isfinite(robust[best]):
        print(f"  ⚠ 所有组合样本内交易数都不足 {min_train_trades} 笔，改用原始得分")
        ranked = sorted(range(len(combos)), key=lambda i: train_stats[i]["mean_r"] * math.sqrt(max(train_stats[i]["n"], 1)),
                        reverse=True)
        best = ranked[0]

    oos = _stats(test_r[best])
    oos["bootstrap_p"] = _bootstrap_p(test_r[best])
    # 全部组合的样本外均值分布（参考：选中的组合在所有组合中的样本外排名）
    oos_rank = sorted(range(len(combos)), key=lambda i: _stats(test_r[i])["mean_r"], reverse=True).index(best) + 1

    profiles = getattr(cfg_store, "profiles", {}) or {}
    enabled_profiles, decisions = [], {}
    for pname, pcfg in profiles.items():
        cal = pcfg.get("calibration") or {}
        need_n = int(cal.get("min_oos_trades", 30))
        max_p = float(cal.get("max_p_value", 0.05))
        ok = oos["n"] >= need_n and oos["mean_r"] > 0 and oos["p"] <= max_p
        decisions[pname] = {"启用": ok, "要求": f"样本外≥{need_n}笔 且 平均R>0 且 p≤{max_p}"}
        if ok:
            enabled_profiles.append(pname)

    def fmt_st(st):
        return (f"笔数 {st['n']:>3}  平均R {st['mean_r']:+.3f}  总R {st['sum_r']:+.2f}  胜率 {st['win_rate']:.0%}"
                f"  t {st['t']:+.2f}  p {st['p']:.3f}")

    print("\n  样本内稳健得分前 5：")
    for i in ranked[:5]:
        print(f"   {combos[i]}  稳健分 {robust[i]:+.2f} | 样本内 {fmt_st(train_stats[i])}")
    print(f"\n  ★ 选中参数：{combos[best]}")
    print(f"    样本内：{fmt_st(train_stats[best])}")
    print(f"    样本外：{fmt_st(oos)}  bootstrap p {oos['bootstrap_p']:.3f}  （样本外均值在 {len(combos)} 组中排第 {oos_rank}）")
    print("    分品种样本外：" + "，".join(f"{c.split(':')[-1]} {len(v)}笔 {sum(v):+.2f}R"
                                     for c, v in sorted(per_coin_test[best].items())))
    for p, d in decisions.items():
        print(f"    档位 {p:<13} → {'✓ 启用' if d['启用'] else '✗ 不启用'}（{d['要求']}）")
    if not enabled_profiles:
        print("    ⚠ 未通过任何档位的显著性要求：该策略不会在任何账户上运行（可增加品种/延长数据后重新校准）。")

    out = {
        "strategy": strategy, "type": scfg0["type"], "interval": iv,
        "calibrated_at": datetime.now().isoformat(timespec="seconds"),
        "coins": sorted(data), "train_frac": train_frac, "grid": grid,
        "params": combos[best], "enabled_profiles": enabled_profiles,
        "in_sample": {k: round(v, 4) if isinstance(v, float) and math.isfinite(v) else v
                      for k, v in train_stats[best].items()},
        "out_of_sample": {k: round(v, 4) if isinstance(v, float) and math.isfinite(v) else v for k, v in oos.items()},
        "oos_rank_among_combos": oos_rank, "n_combos": len(combos),
        "decisions": decisions,
    }
    out_dir = Path(out_dir or cfg_store.dir / "calibrated")
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{strategy}.yaml"
    p.write_text("# 由 `make calibrate` 自动生成，勿手工修改（重新校准会覆盖）\n" +
                 yaml.safe_dump(out, allow_unicode=True, sort_keys=False))
    print(f"\n  已写入 {p}（运行中的引擎会热加载：参数生效，未通过档位的账户自动停用此策略）")
    return out


def run_calibration(cfg_store, args) -> None:
    """main.py calibrate 入口。args: strategy, coins, interval, days, train_frac, account, workers。"""
    strategies = [s.strip() for s in (getattr(args, "strategy", None) or "trend_structure").split(",") if s.strip()]
    coins_arg = getattr(args, "coins", None) or "universe"
    if coins_arg == "universe":
        info = InfoClient(cfg_store.api_url("mainnet"))
        md = MarketData(info)
        md.refresh(cfg_store.settings.get("universe", {}).get("dexs", ["xyz"]))
        coins = md.select_universe(cfg_store.settings.get("universe", {}), force=True)
    else:
        coins = [c.strip() for c in coins_arg.split(",") if c.strip()]
    for s in strategies:
        calibrate(cfg_store, s, coins, getattr(args, "interval", None), float(getattr(args, "days", 400) or 400),
                  float(getattr(args, "train_frac", 0.6) or 0.6), account=getattr(args, "account", None),
                  workers=getattr(args, "workers", None))
