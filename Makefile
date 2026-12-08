# xHyperliquid 一键命令（make help 查看全部）
PY      := .venv/bin/python
ACCOUNT ?=
ARGS    ?=

.DEFAULT_GOAL := help
.PHONY: open close help setup key keys verify key-remove balances fund mainnet-test abstraction universe collect collect-loop backtest \
        calibrate run status positions pnl pnl-sync kill unkill close-all test clean-state

help: ## 显示帮助
	@echo "用法: make <命令> [ACCOUNT=账户名] [ARGS='额外参数']"
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n",$$1,$$2}'

setup: ## 创建虚拟环境并安装依赖
	@test -d .venv || python3 -m venv .venv
	@$(PY) -m pip install -q -U pip
	@$(PY) -m pip install -q -r requirements.txt
	@test -f .env || (cp .env.example .env && chmod 600 .env && echo "已创建 .env（权限 600）")
	@test -f config/accounts.yaml || (cp config/accounts.example.yaml config/accounts.yaml && echo "已创建 config/accounts.yaml（本地文件，不会提交）")
	@mkdir -p state logs
	@echo "✓ 环境就绪"

key: ## 一键配置账户+API钱包私钥（交互式、隐藏输入） 例: make key ACCOUNT=live-main
	@$(PY) scripts/hlq_keys.py add $(if $(ACCOUNT),--account $(ACCOUNT))

keys: ## 列出所有账户及私钥配置状态（不显示私钥）
	@$(PY) scripts/hlq_keys.py list

verify: ## 在线校验账户（API钱包授权/权益，只读） 例: make verify ACCOUNT=live-main
	@$(PY) scripts/hlq_keys.py verify --account $(ACCOUNT)

key-remove: ## 删除某账户的本地私钥文件
	@$(PY) scripts/hlq_keys.py remove --account $(ACCOUNT)

balances: ## 查看账户各 DEX / 现货余额 例: make balances ACCOUNT=live-main
	@$(PY) scripts/treasury_cli.py balances --account $(ACCOUNT)

fund: ## 划转 USDC 到 HIP-3 DEX 例: make fund ACCOUNT=live-main ARGS='--to xyz --usd 100'
	@$(PY) scripts/treasury_cli.py fund --account $(ACCOUNT) $(ARGS)

mainnet-test: ## 主网最小金额实盘链路测试（约$12，需输入YES确认） 例: make mainnet-test ACCOUNT=live-main
	@$(PY) scripts/mainnet_test.py --account $(ACCOUNT) $(ARGS)

abstraction: ## 开启 HIP-3 统一账户（需确认） 例: make abstraction ACCOUNT=live-main
	@$(PY) main.py set-abstraction --account $(ACCOUNT) --mode unifiedAccount $(ARGS)

universe: ## 查看动态美股成交量 TOP10 及评估状态
	@$(PY) main.py universe $(ARGS)

collect: ## 下载 K 线入库（1d/4h/1h/5m/1m）
	@$(PY) main.py collect --intervals 1d,4h,1h,5m,1m $(ARGS)

collect-loop: ## 持续采集 K 线（突破官方 5000 根限制）
	@$(PY) main.py collect --intervals 1d,4h,1h,5m,1m --loop $(ARGS)

backtest: ## 回测 例: make backtest ARGS='--strategy trend_structure --coins universe --intervals 4h,1h'
	@$(PY) main.py backtest $(ARGS)

calibrate: ## 参数样本外校准 + 显著性检验
	@$(PY) main.py calibrate $(ARGS)

run: ## 启动全自动交易引擎（实时监听 + 控制 API）
	@$(PY) main.py run $(ARGS)

status: ## 查看引擎/账户/持仓状态
	@$(PY) main.py status $(ARGS)

positions: ## 具体持仓+浮动盈亏+今日/累计盈亏 例: make positions ACCOUNT=live-main ARGS='--watch 10'
	@$(PY) scripts/positions.py $(if $(ACCOUNT),--account $(ACCOUNT)) $(ARGS)

pnl: ## 历史盈亏报告 例: make pnl ACCOUNT=paper-neutral ARGS='--days 30'
	@$(PY) main.py pnl $(if $(ACCOUNT),--account $(ACCOUNT)) $(ARGS)

pnl-sync: ## 从交易所同步实盘成交/资金费到账本
	@$(PY) main.py pnl --sync $(if $(ACCOUNT),--account $(ACCOUNT)) $(ARGS)

open: ## 手动开仓 例: make open ACCOUNT=live-main COIN=xyz:NVDA SIDE=long USD=50 SL=5 TP=10 LEV=2
	@test -n "$(ACCOUNT)" -a -n "$(COIN)" -a -n "$(SIDE)" || (echo "需要 ACCOUNT= COIN= SIDE=long|short，以及 USD= 或 RISK=（可选 SL= TP= LEV= TRAIL=）"; exit 1)
	@$(PY) main.py trade --account $(ACCOUNT) --coin $(COIN) --side $(SIDE) \
		$(if $(USD),--usd $(USD)) $(if $(RISK),--risk-pct $(RISK)) $(if $(SL),--sl-pct $(SL)) \
		$(if $(TP),--tp-pct $(TP)) $(if $(LEV),--leverage $(LEV)) $(if $(TRAIL),--trail-pct $(TRAIL)) $(ARGS)

close: ## 手动平仓 例: make close ACCOUNT=live-main COIN=xyz:NVDA
	@$(PY) main.py close --account $(ACCOUNT) $(if $(COIN),--coin $(COIN),--all)

kill: ## 紧急停止：所有账户停止开新仓
	@$(PY) main.py kill

unkill: ## 解除紧急停止
	@$(PY) main.py unkill

close-all: ## 平掉某账户全部仓位 例: make close-all ACCOUNT=live-main
	@$(PY) main.py close --account $(ACCOUNT) --all

test: ## 运行单元测试
	@$(PY) -m unittest discover -s tests

clean-state: ## 清空模拟盘状态（不影响私钥和配置）
	@rm -f state/paper_*.json && echo "已清空模拟盘状态"
