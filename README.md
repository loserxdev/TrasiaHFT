# TrasiaHFT

**Hyperliquid HIP-3 美股永续 · 多账户程序化交易 / 回测 / 风控系统**
**Multi-account algorithmic trading, backtesting & risk system for Hyperliquid HIP-3 US-equity perpetuals**

🌏 **官网 / Website: [https://trasia.xyz](https://trasia.xyz)**

[中文](#中文) · [English](#english)

> **关于 Trasia.xyz** —— *Trade Asia.*
> [Trasia.xyz](https://trasia.xyz) 是面向亚洲用户的 Hyperliquid 交易终端：钱包登录后通过 API 钱包授权即可交易
> Hyperliquid 主永续合约与 HIP-3 永续（含美股等 growth mode 市场），支持 TWAP、分批挂单（Scale）、追踪止损、
> 跨市场触发单、网格交易账户等进阶订单，提供中文 / English / 日本語 界面与多种亚洲法币计价显示。
> 本仓库 TrasiaHFT 是配套的开源程序化交易与回测工具，专注 HIP-3 美股永续的多账户自动化策略。
>
> **About Trasia.xyz** —— *Trade Asia.*
> [Trasia.xyz](https://trasia.xyz) is a Hyperliquid trading terminal built for Asian traders. Connect a wallet,
> authorize an API wallet, and trade Hyperliquid core perps and HIP-3 perps (including growth-mode markets such as
> US equities) with advanced orders — TWAP, Scale, trailing stops, cross-market triggers and grid trading accounts —
> in Chinese, English or Japanese, with multiple Asian fiat display currencies.
> TrasiaHFT (this repo) is its companion open-source toolkit for multi-account algorithmic trading and
> backtesting of HIP-3 US-equity perpetuals.

> ⚠️ 本项目仅供研究与学习，不构成投资建议。杠杆交易可能损失全部本金。默认所有账户均为**模拟盘**。
> ⚠️ For research/education only. Not financial advice. Leveraged trading can lose all capital. All accounts default to **paper trading**.

---

<a id="中文"></a>
# 中文

## 目录
1. [功能概览](#1-功能概览)
2. [快速开始（make 一键命令）](#2-快速开始)
3. [私钥与多账户配置](#3-私钥与多账户配置)
4. [资金与 HIP-3 保证金](#4-资金与-hip-3-保证金)
5. [动态品种池：美股成交量 TOP10](#5-动态品种池)
6. [美股 5×23 交易时段与时区](#6-交易时段与时区)
7. [策略体系](#7-策略体系)
8. [手续费与止盈止损](#8-手续费与止盈止损)
9. [回测与参数校准（含当前结果）](#9-回测与参数校准)
10. [风险档位：保守 / 中性 / 激进](#10-风险档位)
11. [盈亏账本与日志](#11-盈亏账本与日志)
12. [主网实盘测试](#12-主网实盘测试)
13. [控制 API](#13-控制-api)
14. [容灾与异常处理](#14-容灾与异常处理)
15. [项目结构](#15-项目结构)
16. [已知限制](#16-已知限制)

## 1. 功能概览

| 能力 | 说明 |
|---|---|
| 交易标的 | Hyperliquid HIP-3 美股永续（`xyz:NVDA`、`xyz:TSLA`…），资产 ID = `100000 + dex序号×10000 + 序号` |
| 动态选品 | 按 24h 成交额 + 日线成交额 EMA 动态选出美股 TOP10，带调度、迟滞防抖、“仅平仓”状态 |
| 多账户 / 多钱包 | 主钱包 + API 钱包、子账户、Vault、多钱包、主网/测试网混合；配置热加载 |
| 全自动交易 | WebSocket 实时价格监听 + K 线收盘驱动策略；自动开平仓、止盈止损、移动止损、仓位管理 |
| 主观交易 | 手动开平仓（CLI / 控制 API），同样走风控 |
| 回测 | 1d / 4h / 1h / 15m / 5m / 1m，含手续费（按品种）、滑点、跳空、强平、时段统计 |
| 校准 | 网格搜索 → 邻域稳健性 → 样本外检验 → 显著性 → 实盘按档位自动启停策略 |
| 风控 | 每笔风险、杠杆、敞口、日内亏损、极端行情熔断、按时段缩仓、止损必须在强平价之前 |
| 容灾 | 交易所原生止损、重启对账、幂等下单、断线降级、KILL 开关、看门狗、文件锁 |
| 账本 | 每笔交易详细记录（滑点、MAE/MFE、R 倍数、手续费、资金费），日报、事件流水、交易所同步 |
| 时区 | 显示统一新加坡时间（UTC+8），美股时段按纽约时间判定（自动处理夏令时） |

## 2. 快速开始

```bash
git clone https://github.com/loserxdev/TrasiaHFT.git && cd TrasiaHFT
make setup                 # 创建 .venv、安装依赖、生成 .env（权限 600）
make universe              # 查看当前美股成交量 TOP10
make collect               # 下载 K 线入库（1d/4h/1h/5m/1m）
make backtest ARGS='--strategy trend_structure --coins universe --intervals 4h'
make calibrate             # 参数校准 + 显著性检验
make run                   # 启动全自动引擎（默认 3 个模拟盘账户）
make status                # 另开终端查看状态
make pnl                   # 盈亏报告
```

`make help` 列出全部命令：

| 命令 | 作用 |
|---|---|
| `make key ACCOUNT=名` | 交互式配置账户 + API 钱包私钥（隐藏输入） |
| `make keys` / `make verify ACCOUNT=名` | 列出账户 / 在线校验 API 钱包授权与余额（只读） |
| `make balances` / `make fund` | 查看各 DEX 余额 / 划转 USDC 到 HIP-3 DEX |
| `make abstraction ACCOUNT=名` | 开启统一账户（HIP-3 自动调用保证金） |
| `make mainnet-test ACCOUNT=名` | 主网最小金额全链路实盘测试 |
| `make collect-loop` | 常驻采集 K 线，突破官方 5000 根限制 |
| `make kill` / `make unkill` / `make close-all` | 紧急停止开仓 / 解除 / 全部平仓 |
| `make positions ACCOUNT=名` | 具体持仓、浮动盈亏、今日/近7天/累计盈亏（`ARGS='--watch 10'` 实时刷新） |
| `make test` | 单元测试（78 个） |

`Ctrl+C` 优雅退出：**不平仓**（交易所侧有原生止损/止盈保护），保存状态并释放锁。

## 3. 私钥与多账户配置

### 一键配置
```bash
make key ACCOUNT=live-main
```
交互流程：网络 → 主钱包地址 → 子账户/Vault（可选）→ **API 钱包私钥（隐藏输入）** → 风险档位 → 策略 → 是否模拟盘 → 在线校验。

- 私钥保存到 `~/.hlq/keys/<账户>.key`（目录 700、文件 600），**不在项目目录、不会进 git**；
  `config/accounts.yaml` 只记录 `secret_file` 路径。
- 校验（只读 `/info`，不签名）：私钥地址是否在主钱包已授权 API 钱包列表中、剩余有效期、各 DEX 权益、账户模式。
- 录入主钱包私钥会警告——请在 <https://app.hyperliquid.xyz/API> 生成 **API 钱包**（只能交易、不能提现）。
- 也可用环境变量：`.env` 中 `HL_KEY_MAIN=0x...`，账户里写 `secret_env: HL_KEY_MAIN`。

### 多账户 / 多钱包
| 场景 | 配置 |
|---|---|
| 主钱包 + API 钱包（推荐） | `account_address` = 主钱包，私钥 = API 钱包 |
| 子账户 | 另加 `vault_address: <子账户地址>` |
| 另一个钱包 / 测试网 | 新增账户条目，`network: testnet` |

- `config/accounts.yaml` 是**本地文件，不提交 git**（含你的钱包地址）；仓库里是模板 `config/accounts.example.yaml`，`make setup` 会自动复制。
- 优先级：`defaults` < `profile`（profiles.yaml）< 账户自身 `risk`。
- 运行中修改 YAML 或调用控制 API 即热加载；写错时保留旧配置。
- 同一 API 钱包签多个子账户会共享 nonce，建议每个子账户用独立 API 钱包。

## 4. 资金与 HIP-3 保证金

**API 钱包本身不持有资金，不需要往 API 钱包转钱**——它替主钱包/子账户签名，交易用的是主钱包（或子账户）的资金。
HIP-3 各 DEX（如 `xyz`）的保证金与主 DEX 隔离，两种方式：

1. **统一账户（推荐）**：`make abstraction ACCOUNT=live-main` → 下单自动调用主 USDC 余额作保证金，无需划转。
2. **划转**：`make fund ACCOUNT=live-main ARGS='--to xyz --usd 100'`（`agentSendAsset`，API 钱包在同一账户的
   主DEX / 现货 / xyz 之间划转；官方规定只能转给自己）。⚠️ 该签名 SDK 未内置，首次请用 `--usd 1` 验证，
   或用 `make mainnet-test ... ARGS='--transfer-test'`。
3. 主钱包 → 子账户划转需主钱包签名，本项目不做。

`make balances ACCOUNT=名` 查看各 DEX、现货余额与账户模式。`km`/`flx` 使用 USDH 抵押，默认只交易 USDC 抵押的 DEX。

## 5. 动态品种池

`settings.yaml → universe`，实现见 `hlq/universe.py`：

- **候选**：`perpCategories = stocks`，DEX `xyz/io`，排除韩股/港股/Pre-IPO（SKHX、SMSN、ANT、SPCX…），24h 成交额 ≥ $5M，同 ticker 多 DEX 只留成交额最大的。
- **排名**：`score = 0.6 × 24h成交额 + 0.4 × 5日日线成交额EMA`（平滑单日异常放量）。
- **动态调度**：盘中每 30 分钟、盘前盘后 60 分钟、夜盘 120 分钟、休市/周末 240 分钟；09:00/09:35/12:00/15:30 ET 锚点强制评估。
- **迟滞**：连续 2 次进入前 10 才入选；连续 2 次跌出前 15 且入选满 4 小时才移出。
- **仅平仓**：移出的品种不再开新仓，已有仓位继续管理到平仓。
- 当前示例（2026-12-08）：NVDA、SOXL、TSLA、SNDK、MU、DRAM、GOOGL、CRWV、AAPL、MSTR。

## 6. 交易时段与时区

2026-12-06 起美股实行 **5×23** 交易制（纽约时间）：

| 时段 | ET | 新加坡时间（冬令时 / 夏令时） |
|---|---|---|
| 夜盘 overnight | 21:00 – 04:00 | 10:00 – 17:00 / 09:00 – 16:00 |
| 盘前 pre | 04:00 – 09:30 | 17:00 – 22:30 / 16:00 – 21:30 |
| 常规 regular | 09:30 – 16:00 | 22:30 – 05:00 / 21:30 – 04:00 |
| 盘后 post | 16:00 – 20:00 | 05:00 – 09:00 / 04:00 – 08:00 |
| 每日休市 | 20:00 – 21:00（周一至周四） | 09:00 – 10:00 / 08:00 – 09:00 |
| 周末 | 周五 20:00 – 周日 21:00 | 周六 09:00 – 周一 10:00（冬令时） |

- HIP-3 永续 7×24 可交易，但休市/周末预言机由盘口内部定价（限定价格带），流动性约为平日 1/13 → 默认休市不开新仓。
- 盘外时段风控更严、仓位系数更小（夜盘 0.3~0.5，盘前盘后 0.5~0.75）。
- `weekend_policy`：`keep` 保留 / `reduce` 周五 19:45 ET 减半 / `flat` 全平。
- **显示时区**：`display_timezone: Asia/Singapore`，日志、账本、报告均为 SGT。

## 7. 策略体系

### 核心：`trend_structure` 趋势结构策略
开单依据全部可客观计算、可回测检验（`hlq/structure.py`，均为时点正确，无未来函数）：

| 依据 | 定义 |
|---|---|
| 日 K 线多空 | 日线波段高低点同时抬高 = 多头，同时降低 = 空头（波段点需右侧 3 根确认） |
| 长周期最高/最低点 | 过去 250 日区间，位置 0 = 长周期最低，1 = 最高 |
| 趋势线 | 多头：两个抬高的日线波段低点连线；空头：两个降低的波段高点连线（对数价格外推） |
| 超买 / 超卖 | k 根标准化收益在**该品种自身历史分布**中的百分位（≤10% 超卖，≥90% 超买），替代 RSI 30/70 固定阈值 |

两类入场：
- **顺势回调（主力）**：日线多头 + 价格回到上升趋势线/波段低点 1 个日 ATR 内 + 日内超卖 + 反转确认（收盘 > 前高）。做空镜像。
- **长周期极值反转**：处于长周期底部 15% + 日线极端超卖 + 结构转强（更高低点或突破下降趋势线）+ 反转确认。做空镜像。

止损在结构位外侧（趋势线/波段低点/长周期低点 − 缓冲 × 日 ATR），**天然较宽**；**不设近端固定止盈，让利润奔跑**：
浮盈 ≥ 1R 后止损跟随最近确认的 4h 波段低点上移（只朝有利方向）；日线多空翻转或有效跌破趋势线离场。

### 辅助策略
| 策略 | 说明 |
|---|---|
| `cross_dex_arb` | 同一 ticker 在 xyz 与 io 的可成交价差 > 阈值时做空贵的、做多便宜的，收敛平仓 |
| `trend_ema` / `mean_revert` / `orb_breakout` | 经典指标策略，仅作对照，需通过校准才会在实盘启用 |

## 8. 手续费与止盈止损

HIP-3 费用（官方 Fees 文档）：`全部费用 = 基础费率 × (1 + deployerFeeScale)`，growth mode 再 × 0.1。

| 品种 | growth mode | taker/边 |
|---|---|---|
| 大部分 xyz 美股（NVDA、TSLA、MU…） | 开启 | ≈ 0.009% |
| xyz:MSTR 等未开启 | 关闭 | ≈ 0.09%（**10 倍**） |

`hlq/fees.py` 按品种实时计算，并用于：
1. **仓位**：单位风险 = 止损距离 + 往返成本（2×taker + 2×时段滑点 + 预估资金费），止损出局亏损 ≈ 风险预算（含费）。
2. **止盈**：设有止盈时距离自动扩大，保证扣费后净盈亏比不低于目标。
3. **过滤**：止盈空间不足往返成本 N 倍（保守 4 / 中性 3 / 激进 2.5）的信号丢弃。
4. **保本价** = 入场价 ± 往返成本。
5. 实盘启动时读取 `userFees` 的实际费率（含分档、质押折扣）。

## 9. 回测与参数校准

```bash
make collect
make backtest ARGS='--strategy trend_structure --coins universe --intervals 4h,1h --days 400'
make calibrate ARGS='--strategy trend_structure --interval 4h'
```

- 官方 K 线每周期只给最近 5000 根（1d ≈ 390 天、4h ≈ 390 天、1h ≈ 208 天、5m ≈ 17 天、1m ≈ 3.5 天）；
  `make collect-loop` 常驻采集，本地库 `state/candles.db` 历史会越积越长。
- 回测：信号下一根开盘成交、按品种费率、滑点、跳空穿越止损按开盘价、同根同时触及止盈止损按止损、
  按笔安全杠杆（保证止损在强平价之前）、强平模拟、按时段统计。
- 校准流程：网格搜索（样本内 60%）→ 邻域稳健得分 → 选中参数仅看一次样本外（40%）→ t 检验 + bootstrap p 值 →
  按档位门槛决定启用（保守：样本外 ≥30 笔、p ≤ 0.05；中性/激进：p ≤ 0.10）。
  结果写入 `config/calibrated/<策略>.yaml`，引擎热加载。
- `calibration_gate: live_only`：**实盘只运行通过检验的策略**；模拟盘照常运行以积累前向样本外证据。

### 当前校准结果（2026-12-08，TOP10 美股，4h，54 组参数）
| | 笔数 | 平均 R | t | p |
|---|---|---|---|---|
| 样本内 | 43 | +0.091 | +0.52 | 0.30 |
| 样本外 | 24 | **−0.131** | −0.88 | 0.81 |

**结论：未通过，三个档位的实盘均不启用。** HIP-3 美股上线仅约 13 个月，日线级别信号样本太少，
目前没有统计证据证明有正期望。系统按设计拦截了它——请以模拟盘前向测试积累数据，定期重新校准。
不建议为“通过”而反复调整参数（过拟合）。

## 10. 风险档位

`config/profiles.yaml`，三档使用同一套信号参数，只区分资金风险：

| | 保守 | 中性 | 激进 |
|---|---|---|---|
| 每笔风险 | 0.3% | 0.75% | 1.5% |
| 杠杆上限 | 3x | 5x | 20x（受品种上限约束） |
| 总敞口 | 2× 权益 | 4× | 8× |
| 日内亏损上限 | 2% | 4% | 8%（触及全平） |
| 最小止盈/成本倍数 | 4 | 3 | 2.5 |
| 夜盘仓位系数 | 0.3 | 0.5 | 0.5 |

任何档位都强制：止损必须在强平价之前（否则自动降杠杆）、有仓必有交易所止损单。

### 动态仓位与杠杆（`hlq/sizing.py`，`profiles.yaml → dynamic`）
每笔开仓前自动计算：
- **风险系数** = 波动率因子（日 ATR 高于目标则降）× 信号强度（超买超卖越极端越高，反转单 ×0.75）× 回撤节流
  （回撤 ≥5% ×0.7、≥10% ×0.5…）× 连亏节流 × 同向集中度，限制在档位 `[min_x, max_x]`（保守档只降不升）。
- **杠杆** = ⌈本笔名义 ÷ 每仓位保证金 × 1.25⌉，再受档位上限、品种上限、止损必须先于强平约束——
  止损越窄杠杆越高，止损越宽杠杆越低。手动单不填 `LEV=` 时同样使用动态杠杆。

### 自动止盈止损与自动平仓
| 机制 | 说明 |
|---|---|
| 初始止损 | 结构位外侧，开仓后立即挂交易所原生止损单 |
| 分批止盈 | 浮盈达到 1.5R / 2R / 3R（保守/中性/激进，已扣费）先平 50% / 33% / 25%，剩余止损移到保本 |
| 移动止损 | 浮盈 ≥1R 后止损跟随最近的 4h 波段低点（多）/高点（空），只朝有利方向移动 |
| 策略离场 | 日线多空翻转、有效跌破/突破趋势线 |
| 风控平仓 | 当日亏损超限（激进档全平）、KILL_CLOSE、周末策略（可选）、品种移出池后只平不开 |

## 11. 盈亏账本与日志

`state/ledger/<账户>/`：

| 文件 | 内容 |
|---|---|
| `trades.csv` | 每笔：策略、入场类型、开平仓时间（SGT/UTC/ET）、持仓时长、参考价/成交价/滑点、初始/最终止损、离场原因、止损移动次数、毛利、开平手续费、资金费、净盈亏、R 倍数、MAE/MFE、前后权益、开仓依据（日线多空、长周期位置、超买卖百分位） |
| `daily.csv` | 按交易日：笔数、胜率、毛利、手续费、资金费、净盈亏、平均 R、累计净值 |
| `events.jsonl` | 全量事件流水：开仓/平仓/部分平仓/止损移动/资金费/拒单/风控暂停/对账/KILL/交易所同步 |
| `fills.jsonl` / `funding.jsonl` | 实盘从交易所同步的逐笔成交与资金费（交易所口径核对） |

```bash
make pnl                                    # 全部账户
make pnl ACCOUNT=paper-neutral ARGS='--days 30'
make pnl-sync ACCOUNT=live-main             # 先从交易所同步成交/手续费/资金费
```
报告按策略、品种、开仓时段、入场类型、方向、离场原因分组，含胜率、净盈亏、平均 R、利润因子、最大回撤。
运行日志：`logs/hlq.log`（20MB 轮转），时间为 SGT。

## 12. 主网实盘测试

```bash
make key ACCOUNT=live-main          # 1. 配置（dry_run 选 n）
make verify ACCOUNT=live-main       # 2. 校验 API 钱包授权 + 余额
make abstraction ACCOUNT=live-main  # 3. 开启统一账户（或 make fund）
make mainnet-test ACCOUNT=live-main # 4. 约 $12、1x 杠杆，输入 YES 确认
```
测试流程：前置检查（该品种已有仓位/挂单则终止）→ IOC 开仓 → 检查交易所止损/止盈触发单 → 移动止损
（先挂新单后撤旧单）→ 平仓 → 检查无残留 → 交易所成交同步进账本。任何一步失败自动市价平仓 + 撤单。
名义金额硬上限 $50。建议在美股常规时段执行。

## 13. 控制 API

默认 `127.0.0.1:18787`，`HLQ_API_TOKEN` 未设置或过弱则不启动。

```bash
T="Authorization: Bearer $HLQ_API_TOKEN"; U=http://127.0.0.1:18787
curl -H "$T" $U/status
curl -H "$T" $U/universe ; curl -H "$T" -X POST $U/universe/evaluate
curl -H "$T" $U/accounts                                  # 永不返回私钥
curl -H "$T" -X POST $U/accounts -d '{"name":"live-2","enabled":false,"dry_run":false,"account_address":"0x...","secret_file":"~/.hlq/keys/live-2.key","profile":"conservative","strategies":["trend_structure"]}'
curl -H "$T" -X POST $U/accounts/paper-neutral/pause      # enable|disable|pause|resume|close_all
curl -H "$T" -X POST $U/strategies/trend_structure -d '{"params":{"os_pct":0.1}}'
curl -H "$T" -X PATCH $U/settings -d '{"market_hours":{"weekend_policy":"reduce"}}'
curl -H "$T" "$U/positions?account=paper-neutral"
curl -H "$T" -X POST $U/trade -d '{"account":"paper-neutral","coin":"xyz:NVDA","side":"long","size_usd":500,"sl_pct":5,"leverage":3}'
curl -H "$T" -X POST $U/close -d '{"account":"paper-neutral","coin":"xyz:NVDA"}'
curl -H "$T" -X POST $U/kill -d '{"close":false}' ; curl -H "$T" -X POST $U/unkill
```
请求体出现 `private_key`/`secret`/`mnemonic` 字段或 64 位十六进制值一律拒绝。远程访问请用 SSH 隧道。

## 14. 容灾与异常处理

| 风险 | 处理 |
|---|---|
| 服务器宕机 / 进程崩溃 | 所有仓位都有交易所原生止损/止盈（`positionTpsl`），宕机期间仍受保护；重启后逐账户对账：孤儿仓位接管并补挂止损，交易所已平仓的记账，数量以交易所为准，补挂失败即市价平仓 |
| 网络中断 / 下单超时 | 每笔订单带 cloid + `expiresAfter`（10 秒）；超时不盲目重发，按 cloid 查询状态，杜绝重复开仓 |
| 止损挂不上 | 重试 3 次（最后一次换 grouping），仍失败立即平仓 |
| WebSocket 断线 | 30 秒心跳、75 秒无消息判定断线、指数退避重连；期间降级 REST 轮询价格并**禁止开新仓** |
| 交易所不可用 / 429 | 账户进入降级模式，退避重试，恢复后自动对账 |
| 极端行情 | 熔断：冲击价差、mark 与 oracle 偏离、1 分钟波动、价格陈旧；盘外更严；平仓滑点逐级放大 1%→3%→5% |
| 跳空穿越止损 | 按笔安全杠杆保证止损在强平价之前；回测按开盘价成交模拟 |
| 日内亏损 / 连续错误 | 超限停止开仓（激进档全平）；连续 5 次下单失败暂停 15 分钟 |
| 重复启动 | 引擎锁 + 每账户 flock 文件锁 |
| 状态文件损坏 | 原子写（tmp + fsync + rename），损坏时以交易所为准重建 |
| 人工紧急干预 | `make kill` / `state/KILL` / `POST /kill`；`KILL_CLOSE` 全部平仓 |
| 主循环卡死 / 时钟漂移 | 看门狗告警；与交易所 Date 头比对（>3 秒告警） |
| dead man's switch | `scheduleCancel` 会连止损单一起撤销，**刻意不启用** |
| 外部监控 | 每轮写 `state/status.json`，超过 3 分钟未更新即告警 |

守护进程（崩溃自动重启）示例：

```xml
<!-- macOS: ~/Library/LaunchAgents/com.trasia.engine.plist -->
<plist version="1.0"><dict>
  <key>Label</key><string>com.trasia.engine</string>
  <key>WorkingDirectory</key><string>/path/to/TrasiaHFT</string>
  <key>ProgramArguments</key><array><string>/path/to/TrasiaHFT/.venv/bin/python</string><string>main.py</string><string>run</string></array>
  <key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>15</integer>
</dict></plist>
```
```ini
# Linux: /etc/systemd/system/trasia.service
[Service]
WorkingDirectory=/opt/TrasiaHFT
ExecStart=/opt/TrasiaHFT/.venv/bin/python main.py run
Restart=always
RestartSec=10
KillSignal=SIGTERM
```

### 生产部署（Linux 服务器 + systemd）
```bash
git clone https://github.com/loserxdev/TrasiaHFT.git ~/TrasiaHFT && cd ~/TrasiaHFT
sudo apt-get install -y python3.12-venv && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
# 从本机安全拷贝（仓库中没有这些文件）：私钥 → ~/.hlq/keys/（700/600）、config/accounts.yaml（改 secret_file 路径）、.env、state/
sudo systemctl enable --now trasia.service        # 单元文件见上方 systemd 示例
journalctl -u trasia -f   或   tail -f logs/hlq.log
```
⚠️ 同一实盘账户只能在一台机器上运行引擎，迁移前务必先停掉旧机器上的引擎。

## 15. 项目结构

开发日志见 [docs/DEVLOG.md](docs/DEVLOG.md)。

```
config/   settings.yaml  accounts.yaml  strategies.yaml  profiles.yaml  calibrated/
hlq/      config.py market.py universe.py sessions.py timeutil.py structure.py fees.py
          feed.py engine.py control_api.py executor_live.py executor_paper.py risk.py state.py
          ledger.py backtest.py calibrate.py treasury.py strategies/
scripts/  hlq_keys.py mainnet_test.py treasury_cli.py
tests/    78 个单元测试（策略无未来函数、回测撮合、强平、执行层幂等、对账、热加载、API 鉴权…）
main.py   CLI      Makefile   一键命令
```

## 16. 已知限制

- HIP-3 美股历史短（约 13 个月），长周期统计样本有限；回测使用当前品种池存在幸存者偏差。
- 外部行情源（Stooq / Yahoo）在测试环境被拦截，长周期分析只用交易所数据。
- `agentSendAsset` 签名格式和“单独一张 positionTpsl 能否被接受”需在入金账户上验证（`make mainnet-test` 会覆盖）。
- unified / portfolioMargin 账户的权益计算基于文档推断，需以真实账户核对。
- 回测无法模拟真实盘口冲击；周末跳空风险大于回测估计。

---

<a id="english"></a>
# English

## Contents
1. [Features](#1-features) · 2. [Quick start](#2-quick-start) · 3. [Keys & multi-account](#3-keys--multi-account) ·
4. [Funding & HIP-3 collateral](#4-funding--hip-3-collateral) · 5. [Dynamic universe](#5-dynamic-universe) ·
6. [Trading hours & timezone](#6-trading-hours--timezone) · 7. [Strategies](#7-strategies) ·
8. [Fees, TP & SL](#8-fees-tp--sl) · 9. [Backtest & calibration](#9-backtest--calibration) ·
10. [Risk profiles](#10-risk-profiles) · 11. [PnL ledger](#11-pnl-ledger) · 12. [Mainnet test](#12-mainnet-test) ·
13. [Control API](#13-control-api) · 14. [Resilience](#14-resilience) · 15. [Limitations](#15-limitations)

## 1. Features

| Capability | Details |
|---|---|
| Instruments | Hyperliquid HIP-3 US-equity perps (`xyz:NVDA`, `xyz:TSLA`, …); asset id = `100000 + dex_index×10000 + index` |
| Dynamic universe | Top-10 US stocks by blended volume (24h notional + daily-notional EMA), session-aware schedule, hysteresis, exit-only state |
| Multi-account / multi-wallet | Master wallet + API (agent) wallet, sub-accounts, vaults, several wallets, mainnet/testnet; hot-reloaded config |
| Fully automated | WebSocket price feed + bar-close strategy dispatch; auto entries/exits, exchange-native TP/SL, trailing stops, position sizing |
| Discretionary | Manual open/close via CLI or control API, still risk-checked |
| Backtesting | 1d / 4h / 1h / 15m / 5m / 1m with per-asset fees, slippage, gaps, liquidation, per-session stats |
| Calibration | Grid search → neighbourhood robustness → out-of-sample test → significance → strategies auto-enabled per profile on live accounts |
| Risk | Risk per trade, leverage, gross exposure, daily loss, extreme-market circuit breakers, session size multipliers, stop must sit before liquidation |
| Resilience | Exchange-native stops, restart reconciliation, idempotent orders, degraded mode, KILL switch, watchdog, file locks |
| Ledger | Per-trade detail (slippage, MAE/MFE, R-multiple, fees, funding), daily rollup, event log, exchange sync |
| Timezone | Everything displayed in Singapore time (UTC+8); market sessions evaluated in New York time (DST-aware) |

## 2. Quick start

```bash
git clone https://github.com/loserxdev/TrasiaHFT.git && cd TrasiaHFT
make setup        # venv + deps + .env (chmod 600)
make universe     # current top-10 US stocks
make collect      # download candles (1d/4h/1h/5m/1m)
make backtest ARGS='--strategy trend_structure --coins universe --intervals 4h'
make calibrate    # parameter calibration + significance test
make run          # start the engine (3 paper accounts by default)
make status ; make pnl
```
Run `make help` for every target (`key`, `keys`, `verify`, `balances`, `fund`, `abstraction`, `mainnet-test`,
`collect-loop`, `kill`, `unkill`, `close-all`, `test`). `Ctrl+C` exits gracefully **without closing positions**
(they stay protected by exchange-side stops).

## 3. Keys & multi-account

```bash
make key ACCOUNT=live-main
```
Interactive: network → master address → optional sub-account/vault → **API-wallet private key (hidden input)** →
risk profile → strategies → paper or live → online verification.

- Keys are stored in `~/.hlq/keys/<account>.key` (dir 700, file 600) — outside the repo, never committed.
  `accounts.yaml` only holds the `secret_file` path (or `secret_env` for an env var in `.env`).
- Verification uses read-only `/info` calls: is the key's address an approved agent of the master wallet, days
  until expiry, per-DEX equity, account abstraction mode.
- Using the master-wallet key triggers a warning — create an **API wallet** at <https://app.hyperliquid.xyz/API>
  (it can trade but cannot withdraw).
- Sub-account: add `vault_address`. Testnet: `network: testnet`. Precedence: `defaults` < `profile` < account `risk`.
- Agents share a nonce set per signer — use a separate API wallet per sub-account.

## 4. Funding & HIP-3 collateral

**An API wallet holds no funds and never needs a transfer** — it only signs for the master/sub-account, whose
balance is used. HIP-3 DEXs (e.g. `xyz`) have collateral separate from the main DEX:

1. **Unified account (recommended)**: `make abstraction ACCOUNT=live-main` — collateral is pulled automatically.
2. **Transfer**: `make fund ACCOUNT=live-main ARGS='--to xyz --usd 100'` (`agentSendAsset`, self-transfers between
   main DEX / spot / xyz). ⚠️ Not in the SDK; verify with `--usd 1` or `make mainnet-test ... ARGS='--transfer-test'` first.
3. Master → sub-account transfers need the master key and are out of scope.

## 5. Dynamic universe

Candidates: `perpCategories = stocks` on `xyz`/`io`, excluding Korean/HK/pre-IPO names, ≥ $5M 24h notional,
one DEX per ticker. Score = `0.6 × 24h notional + 0.4 × 5-day daily-notional EMA`. Re-evaluated every 30 min in
regular hours, 60 min pre/post, 120 min overnight, 240 min when closed, plus forced anchors at 09:00/09:35/12:00/15:30 ET.
Hysteresis: 2 consecutive evaluations inside the top 10 to join; 2 consecutive outside the top 15 plus ≥ 4 h tenure to leave.
Removed names become **exit-only** (no new entries; open positions are still managed).

## 6. Trading hours & timezone

Since 2026-12-06 US equities trade **23×5** (ET): overnight 21:00–04:00, pre 04:00–09:30, regular 09:30–16:00,
post 16:00–20:00, daily break 20:00–21:00 (Mon–Thu), weekend Fri 20:00 → Sun 21:00.
HIP-3 perps trade 24/7, but during the break/weekend the trade.xyz oracle prices from its own book inside bands and
liquidity is ~1/13 of weekdays — so no new entries by default, tighter guards and smaller size off-hours, and an
optional `weekend_policy` (`keep` / `reduce` / `flat` at Fri 19:45 ET). Display timezone: `Asia/Singapore`.

## 7. Strategies

### Core: `trend_structure`
Every entry criterion is objective and testable (`hlq/structure.py`, point-in-time, no look-ahead):

| Criterion | Definition |
|---|---|
| Daily bias | Higher highs + higher lows on confirmed daily swings = bull; lower highs + lower lows = bear |
| Long-cycle high/low | 250-day range; position 0 = cycle low, 1 = cycle high |
| Trendline | Bull: two rising daily swing lows; bear: two falling swing highs (log-price extrapolation) |
| Overbought / oversold | Percentile of the k-bar volatility-normalised return **within the asset's own history** (≤10% oversold, ≥90% overbought) instead of fixed RSI levels |

Setups: **trend pullback** (daily bull + price back within 1 daily ATR of the trendline/swing low + intraday oversold +
reversal close; mirrored for shorts) and **long-cycle reversal** (bottom 15% of the cycle + extreme daily oversold +
structural improvement + reversal close). Stops sit beyond structure (naturally wide). **No near fixed take-profit —
profits run**: after +1R the stop trails below the latest confirmed 4h swing low; exit on a daily bias flip or a
decisive trendline break.

Auxiliary: `cross_dex_arb` (xyz vs io price-gap convergence); `trend_ema`, `mean_revert`, `orb_breakout` kept as
baselines and only allowed live after calibration.

## 8. Fees, TP & SL

HIP-3 all-in fee = `base × (1 + deployerFeeScale)`, × 0.1 under growth mode → ≈ 0.009 %/side for most xyz stocks,
≈ 0.09 % for non-growth names such as MSTR (10×). `hlq/fees.py` computes this per asset and uses it to:
size positions on *stop distance + round-trip cost*, widen take-profits so the **net** reward/risk holds, drop
signals whose reward is < N× cost (4 / 3 / 2.5 by profile), and define the true break-even. Live accounts load
their actual tier from `userFees`.

## 9. Backtest & calibration

The candle API returns only the latest 5000 bars per interval (1d/4h ≈ 390 days, 1h ≈ 208 days, 5m ≈ 17 days,
1m ≈ 3.5 days); `make collect-loop` keeps accumulating into `state/candles.db`. The backtester fills at the next open,
applies per-asset fees and slippage, fills gap-through stops at the open, resolves same-bar TP/SL as SL, caps
leverage per trade so the stop precedes liquidation, and simulates liquidation.

Calibration: grid search on the first 60 % → neighbourhood-averaged score → the chosen set is evaluated **once** on the
last 40 % → t-test and bootstrap p-value → enabled per profile (conservative: ≥30 OOS trades, p ≤ 0.05; others p ≤ 0.10).
`calibration_gate: live_only` means **live accounts only run strategies that passed**; paper accounts keep running to
collect forward out-of-sample evidence.

**Current result (2026-12-08, top-10 stocks, 4h, 54 parameter sets):** in-sample 43 trades, +0.091 R/trade, p = 0.30;
out-of-sample 24 trades, **−0.131 R/trade**, p = 0.81 → **not enabled for any live profile.** With only ~13 months of
HIP-3 history there is no statistical evidence of an edge yet; the gate is doing its job. Forward-test on paper and
re-calibrate periodically rather than tuning until it "passes".

## 10. Risk profiles

| | Conservative | Neutral | Aggressive |
|---|---|---|---|
| Risk per trade | 0.3 % | 0.75 % | 1.5 % |
| Max leverage | 3× | 5× | 20× (capped per asset) |
| Gross exposure | 2× equity | 4× | 8× |
| Daily loss limit | 2 % | 4 % | 8 % (flatten all) |
| Min reward/cost | 4 | 3 | 2.5 |

All profiles share the same signal parameters; every position always has an exchange stop placed before liquidation.

**Dynamic sizing & leverage** (`hlq/sizing.py`, `profiles.yaml → dynamic`): a per-trade risk multiplier = volatility
target × signal extremeness (reversals ×0.75) × drawdown throttle × losing-streak throttle × same-side concentration,
bounded by the profile's `[min_x, max_x]`; leverage = ⌈trade notional ÷ margin per slot × 1.25⌉, capped by the profile,
the asset, and the stop-before-liquidation rule. Manual orders without `LEV=` also use dynamic leverage.

## 11. PnL ledger

`state/ledger/<account>/`: `trades.csv` (strategy, setup, SGT/UTC/ET times, holding time, reference/fill price and
slippage, initial/final stop, exit reason, stop moves, gross, entry/exit fees, funding, net, R-multiple, MAE/MFE,
equity before/after, entry rationale), `daily.csv`, `events.jsonl` (every open/close/partial/stop move/funding/reject/
halt/reconcile/KILL/sync event), and `fills.jsonl` / `funding.jsonl` synced from the exchange.
`make pnl [ACCOUNT=…] [ARGS='--days 30']`, `make pnl-sync ACCOUNT=…`. Logs: `logs/hlq.log` (rotating, SGT).

## 12. Mainnet test

```bash
make key ACCOUNT=live-main ; make verify ACCOUNT=live-main ; make abstraction ACCOUNT=live-main
make mainnet-test ACCOUNT=live-main      # ~$12 notional, 1x, type YES to confirm
```
Pre-checks (aborts if the coin already has a position/orders) → IOC entry → verifies exchange SL/TP triggers →
moves the stop (new first, then cancel old) → closes → verifies nothing is left → syncs fills to the ledger.
Any failure triggers an emergency market close + cancel. Hard cap $50 notional.

## 13. Control API

`127.0.0.1:18787`, Bearer token from `HLQ_API_TOKEN` (refuses to start if missing/weak). Endpoints: `GET /status`,
`GET /universe`, `POST /universe/evaluate`, `GET|POST /accounts`, `DELETE /accounts/<name>`,
`POST /accounts/<name>/{enable|disable|pause|resume|close_all}`, `GET /strategies`, `POST|DELETE /strategies/<name>`,
`PATCH /settings`, `GET /positions`, `POST /trade`, `POST /close`, `POST /kill`, `POST /unkill`, `POST /reload`.
Bodies containing private-key-like fields or 64-hex values are rejected. Use an SSH tunnel for remote access.

## 14. Resilience

- **Crash / server down**: every position carries exchange-native `positionTpsl` stops; on restart each account is
  reconciled (orphans adopted and protected, exchange-closed trades booked, sizes follow the exchange; if protection
  cannot be placed the position is closed).
- **Network loss / timeouts**: cloid + 10 s `expiresAfter` on every action; never blind-retry an entry — query by cloid.
- **Stop placement failure**: 3 attempts, then immediate close.
- **WebSocket drop**: 30 s ping, 75 s stale detection, exponential backoff; REST polling fallback with **no new entries**.
- **Exchange unavailable / 429**: per-account degraded mode, backoff, auto-reconcile on recovery.
- **Extreme markets**: spread / mark-oracle deviation / 1-min move / stale-price breakers, stricter off-hours,
  close slippage escalates 1 % → 3 % → 5 %.
- **Loss controls**: daily loss halt, pause after 5 consecutive order errors.
- **Ops**: engine + per-account file locks, atomic state writes, KILL / KILL_CLOSE switch, watchdog, clock-drift check,
  `state/status.json` heartbeat; `scheduleCancel` is intentionally **disabled** because it would also cancel stops.
  launchd / systemd examples are in the Chinese section above.

## 15. Limitations

- Short HIP-3 history (~13 months) limits long-cycle statistics; backtests over the current universe carry survivorship bias.
- External data sources were blocked in the dev environment; only exchange data is used.
- `agentSendAsset` signing and stand-alone `positionTpsl` acceptance must be confirmed on a funded account (covered by `make mainnet-test`).
- Unified/portfolio-margin equity calculation is inferred from docs; verify against a real account.
- Backtests cannot model real order-book impact; weekend gap risk exceeds backtest estimates.

## License

未指定许可证 / No license specified yet.
