"""配置加载 + 热更新 + 多账户解析。

三份 YAML：settings.yaml / accounts.yaml / strategies.yaml。
ConfigStore 会记录 mtime，engine 每轮调用 reload_if_changed() 实现热加载；
控制 API 通过 save_* 方法写回文件（原子写）。
私钥永远不写进配置，只保存引用（secret_env / secret_file）。
"""
from __future__ import annotations

import copy
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("HLQ_CONFIG_DIR", ROOT / "config"))

ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
STRATEGY_TYPES = {"trend_structure", "trend_ema", "mean_revert", "orb_breakout", "cross_dex_arb"}


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """极简 .env 解析（不覆盖已存在的环境变量）。"""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def deep_merge(base: dict, over: dict | None) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


@dataclass
class RiskConfig:
    capital_usd: float | None = None
    paper_capital_usd: float = 10000
    risk_per_trade_pct: float = 0.5
    max_leverage: int = 5
    max_positions: int = 6
    max_notional_per_symbol_usd: float = 3000
    max_gross_exposure_x: float = 3
    daily_loss_limit_pct: float = 3
    close_all_on_daily_limit: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> "RiskConfig":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class AccountConfig:
    name: str
    account_address: str
    network: str = "mainnet"
    api_url: str | None = None
    enabled: bool = True
    dry_run: bool = True
    secret_env: str | None = None
    secret_file: str | None = None
    vault_address: str | None = None
    strategies: list[str] = field(default_factory=list)
    risk: RiskConfig = field(default_factory=RiskConfig)
    profile: str | None = None
    profile_cfg: dict = field(default_factory=dict)   # profiles.yaml 中该档位完整配置（stops/fee_aware/session_size_x 等）
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def query_address(self) -> str:
        """查询仓位用的地址：子账户/Vault 优先。"""
        return (self.vault_address or self.account_address).lower()

    def load_secret(self) -> str:
        key = None
        if self.secret_env:
            key = os.environ.get(self.secret_env)
        if not key and self.secret_file:
            p = Path(os.path.expanduser(self.secret_file))
            if p.exists():
                key = p.read_text().strip()
        if not key or not key.startswith("0x") or len(key) != 66:
            raise RuntimeError(
                f"账户 {self.name}: 找不到有效私钥（secret_env={self.secret_env}, secret_file={self.secret_file}）"
            )
        return key

    def public_view(self) -> dict:
        """给控制 API 返回的视图（不含任何密钥内容）。"""
        d = copy.deepcopy(self.raw)
        d["secret_configured"] = self._secret_present()
        return d

    def _secret_present(self) -> bool:
        try:
            self.load_secret()
            return True
        except RuntimeError:
            return False

    def fingerprint(self) -> str:
        """配置指纹：变化时 AccountManager 重建该账户的运行实例。"""
        return yaml.safe_dump(self.raw, sort_keys=True)


def validate_account(d: dict) -> list[str]:
    errs = []
    name = d.get("name", "")
    if not NAME_RE.match(str(name)):
        errs.append("name 只能包含字母数字 _ . -")
    # 只对"已启用的实盘账户"做严格校验，未启用的模板可以保留占位符
    if d.get("enabled", True) and not d.get("dry_run", True):
        addr = str(d.get("account_address", ""))
        if not ADDR_RE.match(addr):
            errs.append("实盘账户 account_address 必须是 0x 开头 42 位地址")
        if not d.get("secret_env") and not d.get("secret_file"):
            errs.append("实盘账户必须配置 secret_env 或 secret_file")
    if d.get("enabled", True) and d.get("vault_address") and not ADDR_RE.match(str(d["vault_address"])):
        errs.append("vault_address 格式错误")
    for k in ("private_key", "secret", "key"):
        if k in d:
            errs.append(f"禁止在配置中直接写私钥字段 '{k}'，请使用 secret_env / secret_file")
    if not isinstance(d.get("strategies", []), list):
        errs.append("strategies 必须是列表")
    return errs


def validate_strategy(name: str, d: dict) -> list[str]:
    errs = []
    if not NAME_RE.match(name):
        errs.append("策略名格式错误")
    if d.get("type") not in STRATEGY_TYPES:
        errs.append(f"type 必须是 {sorted(STRATEGY_TYPES)}")
    sym = d.get("symbols", "universe")
    if sym != "universe" and not isinstance(sym, list):
        errs.append("symbols 必须是 'universe' 或列表")
    return errs


def _read_yaml(p: Path) -> dict:
    if not p.exists():
        return {}
    return yaml.safe_load(p.read_text()) or {}


def _atomic_write_yaml(p: Path, data: Any) -> None:
    # 程序化写回会丢失 YAML 注释：首次写回前保留一份带注释的原始备份
    bak = p.with_suffix(p.suffix + ".orig")
    if p.exists() and not bak.exists():
        bak.write_text(p.read_text())
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    os.replace(tmp, p)


class ConfigStore:
    def __init__(self, config_dir: Path = CONFIG_DIR):
        self.dir = Path(config_dir)
        self.lock = threading.RLock()
        self._mtimes: dict[str, float] = {}
        self.settings: dict = {}
        self.accounts_doc: dict = {}
        self.strategies: dict = {}
        self.profiles: dict = {}
        self.calibrated: dict = {}
        self.version = 0
        self.reload()

    # ---------- 读取 ----------
    def _paths(self):
        return {
            "settings": self.dir / "settings.yaml",
            "accounts": self.dir / "accounts.yaml",
            "strategies": self.dir / "strategies.yaml",
            "profiles": self.dir / "profiles.yaml",
        }

    def _current_mtimes(self):
        m = {k: (p.stat().st_mtime if p.exists() else 0) for k, p in self._paths().items()}
        cal = self.dir / "calibrated"
        if cal.exists():
            for f in cal.glob("*.yaml"):
                m[f"cal:{f.name}"] = f.stat().st_mtime
        return m

    def _load_calibrated(self, strategies: dict) -> dict:
        """合并 config/calibrated/<策略>.yaml 的参数（策略配置 use_calibrated: false 可关闭）。"""
        out = {}
        cal = self.dir / "calibrated"
        if not cal.exists():
            return out
        for f in cal.glob("*.yaml"):
            try:
                d = yaml.safe_load(f.read_text()) or {}
            except yaml.YAMLError:
                continue
            name = d.get("strategy") or f.stem
            if name in strategies and strategies[name].get("use_calibrated", True):
                strategies[name].setdefault("params", {}).update(d.get("params") or {})
                out[name] = d
        return out

    def reload(self) -> None:
        with self.lock:
            p = self._paths()
            settings = _read_yaml(p["settings"])
            accounts = _read_yaml(p["accounts"])
            strategies = _read_yaml(p["strategies"])
            profiles = _read_yaml(p["profiles"])
            # 校验：失败则保留旧配置
            for a in accounts.get("accounts", []) or []:
                errs = validate_account(a)
                if errs:
                    raise ValueError(f"accounts.yaml 账户 {a.get('name')}: {errs}")
            for n, s in (strategies or {}).items():
                errs = validate_strategy(n, s)
                if errs:
                    raise ValueError(f"strategies.yaml 策略 {n}: {errs}")
            for a in accounts.get("accounts", []) or []:
                if a.get("profile") and a["profile"] not in profiles:
                    raise ValueError(f"accounts.yaml 账户 {a.get('name')}: 未知 profile {a['profile']}")
            self.calibrated = self._load_calibrated(strategies)
            self.settings, self.accounts_doc, self.strategies = settings, accounts, strategies
            self.profiles = profiles
            self._mtimes = self._current_mtimes()
            self.version += 1

    def reload_if_changed(self) -> bool:
        if self._current_mtimes() != self._mtimes:
            self.reload()
            return True
        return False

    # ---------- 账户 ----------
    def accounts(self, include_disabled: bool = False) -> list[AccountConfig]:
        with self.lock:
            defaults = self.accounts_doc.get("defaults", {}) or {}
            out = []
            for a in self.accounts_doc.get("accounts", []) or []:
                prof = self.profiles.get(a.get("profile"), {}) if a.get("profile") else {}
                # 优先级：defaults < profile < 账户自身配置
                merged = deep_merge(deep_merge(defaults, {"risk": prof.get("risk", {})}), a)
                if not include_disabled and not merged.get("enabled", True):
                    continue
                net = merged.get("network", "mainnet")
                api_url = merged.get("api_url") or self.settings.get("networks", {}).get(net, {}).get("api_url")
                strats = list(merged.get("strategies", []))
                kept = []
                for sn in strats:
                    cal = self.calibrated.get(sn)
                    # 账户级 calibration_gate 优先于全局设置（live_only | all | off）
                    gate = merged.get("calibration_gate") or self.settings.get("calibration_gate", "live_only")
                    gated = gate == "all" or (gate == "live_only" and not merged.get("dry_run", True))
                    # 实盘：必须"有校准结果且该档位通过"才自动运行；未校准 = 未验证，同样不运行
                    if gated and (cal is None or
                                  (a.get("profile") or "neutral") not in (cal.get("enabled_profiles") or [])):
                        continue
                    kept.append(sn)
                merged["strategies"] = kept
                out.append(
                    AccountConfig(
                        name=merged["name"],
                        account_address=str(merged.get("account_address", "")),
                        network=net,
                        api_url=api_url,
                        enabled=merged.get("enabled", True),
                        dry_run=merged.get("dry_run", True),
                        secret_env=merged.get("secret_env"),
                        secret_file=merged.get("secret_file"),
                        vault_address=merged.get("vault_address"),
                        strategies=list(merged.get("strategies", [])),
                        risk=RiskConfig.from_dict(merged.get("risk", {})),
                        profile=a.get("profile"),
                        profile_cfg=prof,
                        raw=a,
                    )
                )
            return out

    def get_account(self, name: str) -> AccountConfig | None:
        return next((a for a in self.accounts(include_disabled=True) if a.name == name), None)

    def upsert_account(self, d: dict) -> None:
        errs = validate_account(d)
        if errs:
            raise ValueError(errs)
        with self.lock:
            doc = copy.deepcopy(self.accounts_doc)
            lst = doc.setdefault("accounts", [])
            for i, a in enumerate(lst):
                if a.get("name") == d["name"]:
                    lst[i] = deep_merge(a, d)
                    break
            else:
                lst.append(d)
            _atomic_write_yaml(self._paths()["accounts"], doc)
            self.reload()

    def delete_account(self, name: str) -> bool:
        with self.lock:
            doc = copy.deepcopy(self.accounts_doc)
            before = len(doc.get("accounts", []))
            doc["accounts"] = [a for a in doc.get("accounts", []) if a.get("name") != name]
            if len(doc["accounts"]) == before:
                return False
            _atomic_write_yaml(self._paths()["accounts"], doc)
            self.reload()
            return True

    def set_account_enabled(self, name: str, enabled: bool) -> None:
        self.upsert_account({**(self.get_account(name).raw if self.get_account(name) else {"name": name}),
                             "enabled": enabled})

    # ---------- 策略 ----------
    def upsert_strategy(self, name: str, d: dict) -> None:
        with self.lock:
            merged = deep_merge(self.strategies.get(name, {}), d)
            errs = validate_strategy(name, merged)
            if errs:
                raise ValueError(errs)
            doc = copy.deepcopy(self.strategies)
            doc[name] = merged
            _atomic_write_yaml(self._paths()["strategies"], doc)
            self.reload()

    def delete_strategy(self, name: str) -> bool:
        with self.lock:
            if name not in self.strategies:
                return False
            doc = copy.deepcopy(self.strategies)
            doc.pop(name)
            _atomic_write_yaml(self._paths()["strategies"], doc)
            self.reload()
            return True

    def update_settings(self, patch: dict) -> None:
        with self.lock:
            doc = deep_merge(self.settings, patch)
            _atomic_write_yaml(self._paths()["settings"], doc)
            self.reload()

    # ---------- 便捷 ----------
    def api_url(self, network: str) -> str:
        return self.settings.get("networks", {}).get(network, {}).get("api_url", "https://api.hyperliquid.xyz")

    @property
    def costs(self) -> dict:
        return self.settings.get("costs", {})
