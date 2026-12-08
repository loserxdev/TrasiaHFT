# TrasiaHFT 开发日志 / Development Log

> 时间均为新加坡时间（SGT, UTC+8）。

---

## 2026-12-08 · v0.1 初始版本

提交：`a768e22`（初始版本）、`9d2ce8e`（README 加入 trasia.xyz 介绍）

### 1. 需求演进（按提出顺序）

| # | 需求 | 落地 |
|---|---|---|
| 1 | 参考 Hyperliquid 全部 API 文档，做美股成交量 TOP10 的多空策略：自动开平仓、止盈止损、仓位管理 | 全套 API 调研；HIP-3 资产 ID、精度、签名、TP/SL grouping 等 |
| 2 | API 动态配置，支持多账户、多钱包地址 | `config/*.yaml` 热加载 + 控制 API；主钱包/API 钱包/子账户/测试网 |
| 3 | 1d / 1h / 5m / 1m 回测；全自动交易，同时监听价格 | 回测器 + K 线 SQLite 缓存；WebSocket allMids 实时监听 |
| 4 | 充分考虑极端行情、网络中断、服务器宕机 | 交易所原生止损、cloid 幂等、重启对账、断线降级、熔断、KILL 开关 |
| 5 | 开多个子代理并行开发 | 3 个子代理：策略+回测 / 执行+风控+容灾 / 引擎+行情+API+CLI |
| 6 | 日志和输出用中文 | 全部日志、报告、API 消息中文 |
| 7 | TOP10 动态评估，需要动态时间策略 | `UniverseManager`：按时段调度 + 锚点 + 混合排名 + 迟滞 + 仅平仓 |
| 8 | 美股已是 5×23 交易制，要搜最新资料 | 核实 2026-12-06 上线的 23/5 时段；`hlq/sessions.py` |
| 9 | 杠杆和策略激进一些 → 再做保守/中性/激进几套，止损放宽，止盈止损考虑手续费 | `profiles.yaml` 三档；`hlq/fees.py` 按品种费率；费用感知止盈止损 |
| 10 | 指标开单依据太主观，要严谨；超买超卖是核心；看长周期高低点和日 K 多空；做趋势线行情、放宽止盈让利润奔跑 | 核心策略 `trend_structure` + `hlq/structure.py`；校准与显著性检验 |
| 11 | 私钥如何配置，做 `make xxx` 一键配置 | `Makefile` + `scripts/hlq_keys.py`（隐藏输入、600 权限、在线校验） |
| 12 | 历史盈亏需要详细日志 | `hlq/ledger.py`：trades / daily / events / 交易所同步 |
| 13 | 自动从主钱包划转资金到 API 账号 | 澄清：API 钱包不持资金；提供统一账户与 `agentSendAsset` 划转 |
| 14 | 直接做主网测试 | `scripts/mainnet_test.py`（约 $12 全链路，需用户私钥） |
| 15 | 基准时间用 UTC+8 新加坡时间 | `hlq/timeutil.py`，显示 SGT，时段判定仍用纽约时间 |
| 16 | 推送到 TrasiaHFT，中英文 README，开头介绍 trasia.xyz | 已推送 |

### 2. 关键调研结论

- **美股永续在 HIP-3**：主要在 `xyz` DEX（trade.xyz），`io` 有部分同名合约；`km`/`flx` 用 USDH 抵押（默认不交易）。
- **资产 ID**：`100000 + perp_dex_index × 10000 + index_in_meta`（如 `xyz:NVDA` = 110002）。
- **K 线**：`candleSnapshot` 每周期只给最近 5000 根；HIP-3 美股日线约 390 天（2025-11 上线）。
- **5×23 制**（2026-12-06 起）：周日 21:00 ET → 周五 20:00 ET，周一至周四 20:00–21:00 休市；
  trade.xyz 预言机周五 20:00 → 周日 20:05 ET 由盘口内部定价（限定价格带），周末流动性约平日 1/13。
- **手续费**：全部费用 = 基础费率 × (1 + deployerFeeScale)，growth mode 再 ×0.1；
  大部分 xyz 美股 ≈ 0.009%/边，`xyz:MSTR` 未开 growth ≈ 0.09%/边（差 10 倍）。
- **TP/SL grouping**：选 `positionTpsl`。`normalTpsl` 在 IOC 部分成交后会撤掉子单，导致有仓无止损。
- **scheduleCancel（dead man's switch）**：会连止损触发单一起撤销，**刻意不启用**。
- **API 钱包**：只签名不持资金；`agentSendAsset` 只能在同一账户内（主DEX/现货/HIP-3 DEX）划转。
- **外部行情源**：Stooq、Yahoo 在开发环境被拦截，仅使用交易所数据。

### 3. 架构

```
config/   settings / accounts / strategies / profiles / calibrated（热加载）
hlq/
  config.py      配置加载、校验、原子写回，defaults < profile < 账户 合并，校准结果合并与实盘门槛
  market.py      Info 接口、HIP-3 元数据（含 growth mode / 费率系数）、K 线缓存
  universe.py    动态 TOP10（调度 / 混合排名 / 迟滞 / 仅平仓）
  sessions.py    5×23 时段        timeutil.py  SGT 显示
  structure.py   波段点 / 日线多空 / 趋势线 / 长周期区间 / 统计化超买超卖
  fees.py        按品种费率 + 费用感知止盈止损
  feed.py        WebSocket 多 DEX allMids（心跳、重连）
  engine.py      主循环 + AccountRunner（每账户独立）
  executor_live.py / executor_paper.py / risk.py / state.py   执行、风控、状态与对账
  ledger.py      盈亏账本      backtest.py / calibrate.py   回测与校准
  treasury.py    余额与保证金划转    control_api.py  本地控制 API
scripts/  hlq_keys.py（私钥配置） mainnet_test.py（主网测试） treasury_cli.py
```

### 4. 重要设计决策

1. **私钥永不进配置或仓库**：只存引用；控制 API 拒绝任何私钥类字段或 64 位十六进制值。
2. **有仓必有交易所止损**：止损挂不上就立即平仓；宕机期间仓位仍受保护。
3. **按笔安全杠杆**：止损距离 ×1.2 + 维持保证金率决定杠杆上限，保证止损先于强平
   （修复前结构宽止损在 5x 下回测出现 3 次强平，修复后为 0）。
4. **风险含成本**：仓位按“止损距离 + 往返成本”计算；止盈空间不足 N 倍成本的信号丢弃。
5. **三档只区分资金风险**：信号参数共用一套校准结果，避免“为激进而激进”的拍脑袋参数。
6. **先验证后上实盘**：`calibration_gate: live_only`——实盘只运行通过样本外显著性检验的策略，模拟盘继续前向测试。
7. **时区**：显示 SGT；美股时段判定始终按纽约时间（自动处理夏令时）。

### 5. 纠正记录

- 早期为“激进版”拍定的 9/21 EMA、1.5 ATR 止损、RSI(7) 等参数**没有任何数据依据**，经用户指出后删除，
  改为由数据校准；超买超卖改用“相对自身历史分布的百分位”而非固定阈值。
- 配置写回会丢失 YAML 注释 → 首次写回前保留 `.orig` 备份（已加入 `.gitignore`）。
- 账本 R 倍数最初按剩余仓位计算 → 改为按原始开仓数量。

### 6. 验证结果

- **单元测试**：78 个全部通过（策略无未来函数、回测撮合/跳空/强平、执行层幂等与止损失败平仓、对账、
  热加载、KILL、API 鉴权、结构识别）。
- **testnet 冒烟**：随机私钥请求可达服务器，拒单被正确分类为中文错误。
- **实时运行**：3 个模拟盘账户 + WebSocket 实时价格 + K 线收盘分发 + 热加载，SIGINT 优雅退出，无异常。
- **主网测试脚本**：用模拟执行器空跑全流程通过；**真实主网测试待用户配置私钥后执行**。
- **核心策略校准**（TOP10，4h，54 组参数，样本内 60% / 样本外 40%）：

  | | 笔数 | 平均 R | t | p |
  |---|---|---|---|---|
  | 样本内 | 43 | +0.091 | +0.52 | 0.30 |
  | 样本外 | 24 | −0.131 | −0.88 | 0.81 |

  **结论：未通过，实盘三档均不启用**；模拟盘继续前向测试积累数据。

- **辅助策略回测**（默认风控）：`trend_ema` NVDA 1h +5.4%（46 笔，夏普 2.3）但 TSLA 1h −2.9%、
  1m/5m 全部为负；`cross_dex_arb` xyz/io NVDA 7 笔 −0.54%，且全部发生在休市时段。均未做显著性校准。

### 6.1 补充（同日）

- 新增 `make positions`（`scripts/positions.py`）：无需启动引擎，实盘只读查询交易所、模拟盘读本地状态；
  显示每个持仓的开仓价/现价/名义/浮动盈亏/保证金收益率/杠杆/强平价/止损/止盈/持仓时长/策略，
  以及账户权益、敞口倍数、今日/近 7 天/累计已实现、手续费、资金费；`--watch N` 实时刷新。
- 隐私修复：`config/accounts.yaml` 含用户真实钱包地址，改为本地文件（.gitignore），仓库改放模板
  `config/accounts.example.yaml`，`make setup` 自动复制。

- 新增 `make open` / `make close` 手动开平仓快捷命令。
- **安全修复**：校准门槛原先只拦"校准未通过"的策略，未校准的策略在实盘会放行（live-main 配置了 trend_ema 将被自动运行）。
  改为实盘必须"有校准结果且该档位通过"才自动运行；手动开仓不受影响。

- **动态仓位/杠杆**（`hlq/sizing.py`）：每笔开仓前按 波动率目标 / 信号强度（超买超卖极端度、反转单打折）/
  账户回撤 / 连亏 / 同向集中度 计算风险系数（限制在 profile 的 [min_x, max_x]）；杠杆按"本笔名义 ÷ 每仓位保证金"
  动态计算，再受档位上限、品种上限、止损先于强平约束。手动单未指定杠杆时也用动态杠杆（原来默认用到账户上限）。
  测试 85 个全部通过。

- 账户级 `calibration_gate` 覆盖全局设置。按用户决定，`live-main`（实盘·中性）设为 `calibration_gate: off`，
  自动运行 `trend_structure`（未通过样本外检验，用户知情后选择正常档位全自动）。其他实盘账户仍受门槛保护。

- **主网测试发现并修复**（13:10 SGT，xyz:NVDA 0.09）：止损单实际已被交易所接受（返回 `waitingForTrigger`，
  oid 628885093148），但刚提交时 `orderStatus` 约 1 秒后才能查到，程序只查一次 → 误判"止损挂单失败"并市价平仓
  （安全机制正确生效，无裸仓，损失≈手续费）。修复：轮询确认最多 6 秒 + 挂单列表按 cloid 匹配；已被接受但无法确认时
  不重试（避免重复止损单）。另：单独提交的 positionTpsl 止损单在交易所显示 `isPositionTpsl=false`，按普通 reduceOnly
  触发单处理，仓位平掉后会被交易所自动撤销（`reduceOnlyCanceled`）。新增 3 个回归测试。

- **分批止盈**（engine `_partial_take_profit`，`profiles.yaml → take_profit`）：浮盈达到 partial_r × 初始风险（含往返成本）
  时平掉 partial_frac（保守 1.5R/50%、中性 2R/33%、激进 3R/25%），剩余仓位止损移到含手续费的保本价，继续由结构/移动止损
  跟随；每仓位只执行一次，分批后任一部分 < $10 则跳过；配对腿与孤儿仓位不参与。回测器尚未模拟分批止盈。

- **主网全链路测试通过**（13:20 SGT，xyz:NVDA 0.09 ≈ $12，1x）：IOC 开仓 @133.29 → 交易所止损单挂单并确认 →
  移动止损 126.65 → 127.96（先挂新后撤旧）→ 平仓 @133.29 → 无残留仓位/挂单 → 交易所成交同步入账本。
  本次净盈亏 −$0.0022（手续费）。账户模式 unifiedAccount，HIP-3 保证金自动调用正常。

### 7. 待办

- [x] 用户执行 `make key` → `make verify` → `make abstraction` → `make mainnet-test` 完成主网实测
- [x] 主网确认：单独提交的止损触发单被接受（按普通 reduceOnly 触发单处理）；统一账户下权益读取正常
- [ ] 主网确认：`agentSendAsset` 签名（`--transfer-test`，统一账户模式下非必需）
- [ ] `make collect-loop` 常驻采集，数据积累后重新 `make calibrate`
- [ ] `RiskManager.size_signal` 原生支持 `risk_per_unit_net` 与外部仓位系数（目前由 engine 折算）
- [ ] `reconcile` 返回结构化事件，账本出场价更准确
- [ ] 资金费率 / 溢价（mark vs oracle）作为拥挤度过滤因子（`fundingHistory` 仅约 20 天历史）
- [ ] 补充许可证（LICENSE）
- [ ] 回测器支持分批止盈，使回测与实盘出场规则一致
