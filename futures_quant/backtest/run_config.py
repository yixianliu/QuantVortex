"""回测运行配置：一次回测的完整、可序列化参数快照（第 3 期）。

为什么需要它：
    历史回测的入参散落在 `Config` 账户/风控/回测三个 dataclass 里，调用方
    （UI、进化引擎、脚本）各自构造，导致「同一结果到底用了什么参数」无法
    回答。本模块把一次运行的**全部**输入集中成 `BacktestConfig`：
        - 策略名与策略参数；
        - 数据区间 / 周期 / 预热根数；
        - 账户参数（初始资金、保证金率、乘数、手续费、平今折扣）；
        - 成本模型（滑点模式与参数、换月成本开关与价差口径、挂单过期）；
        - 风控参数（整块 RiskConfig，避免「非交易时段阻断」这类隐式开关漏记）；
        - 真实主力换月开关、随机种子、备注。
    注意与 `futures_quant.config.settings.BacktestConfig`（全局默认值）不同：
    这里是**单次运行级**快照，所有字段都必须显式记录，不接受隐式默认值。

设计要点：
    - 快照中保留 account/backtest/risk 三段**完整字典**（由全局 Config 的
      `asdict` 派生），因此全局配置新增字段时不会漏记；
    - `to_settings()` 按 dataclass 字段名过滤重建 Config，未知键忽略，
      保证老快照在新版本上仍可复跑；
    - `params_hash()` 是对规范化 JSON 的 sha1，用于派生 run_id 与比对。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields, replace
from typing import Any, Dict, Mapping, Optional

# 快照结构版本：字段增删时递增，复跑端可据此做兼容处理
SNAPSHOT_SCHEMA_VERSION = 1

# 参与快照的三段全局配置字段（由 Config 的 asdict 直接展开）
_ACCOUNT_SECTION = "account"
_BACKTEST_SECTION = "backtest"
_RISK_SECTION = "risk"


def _canonical_json(obj: Any) -> str:
    """稳定 JSON：键排序 + 紧凑分隔符，保证同内容必然同字符串。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(", ", ":"), default=str)


def _copy_dict(d: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """拷贝为普通 dict（frozen dataclass 只冻结绑定，不冻结内容，故显式拷贝一份）。"""
    return dict(d or {})


def _filtered(cls: Any, data: Mapping[str, Any]) -> Any:
    """按目标 dataclass 的字段名过滤构造，未知键忽略（兼容老快照）。"""
    allowed = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in allowed})


@dataclass(frozen=True)
class BacktestConfig:
    """单次回测的完整参数快照（可 JSON 序列化、可落库、可复跑）。"""

    # ---- 元信息 ----
    schema_version: int = SNAPSHOT_SCHEMA_VERSION
    notes: str = ""

    # ---- 策略 ----
    strategy_name: str = "trend_following"
    strategy_params: Dict[str, Any] = field(default_factory=dict)

    # ---- 数据窗口 ----
    symbol: str = ""
    start: str = ""
    end: str = ""
    period: str = "D"
    warmup: int = 0

    # ---- 全局配置三段（完整展开，不允许隐式默认值） ----
    account_params: Dict[str, Any] = field(default_factory=dict)
    backtest_params: Dict[str, Any] = field(default_factory=dict)
    risk_params: Dict[str, Any] = field(default_factory=dict)

    # ---- 可复现性 ----
    seed: Optional[int] = None

    def __post_init__(self) -> None:
        # 显式拷贝，避免调用方后续修改外部 dict 影响已生成快照
        object.__setattr__(self, "strategy_params", _copy_dict(self.strategy_params))
        object.__setattr__(self, "account_params", _copy_dict(self.account_params))
        object.__setattr__(self, "backtest_params", _copy_dict(self.backtest_params))
        object.__setattr__(self, "risk_params", _copy_dict(self.risk_params))

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    @classmethod
    def from_settings(
        cls,
        cfg: Any,
        *,
        symbol: str,
        start: str,
        end: str,
        period: str = "D",
        warmup: int = 0,
        strategy_name: str = "trend_following",
        strategy_params: Optional[Mapping[str, Any]] = None,
        initial_capital: Optional[float] = None,
        enable_dominant_roll: Optional[bool] = None,
        seed: Optional[int] = None,
        notes: str = "",
    ) -> "BacktestConfig":
        """从全局 Config 捕获一次运行的全部参数。

        参数:
            cfg: 全局 `futures_quant.config.settings.Config`
            initial_capital: 显式覆盖账户初始资金；None 时用全局值
            enable_dominant_roll: 显式覆盖真实主力换月开关；None 时用全局值
            seed: 随机种子；None 时取 `cfg.evolution.seed`（进化引擎默认种子）
        """
        from ..config.settings import AccountConfig, BacktestConfig as _BT, RiskConfig

        account = dict(vars(cfg.account))
        backtest = dict(vars(cfg.backtest))
        risk = dict(vars(cfg.risk))
        if initial_capital is not None:
            account["initial_capital"] = float(initial_capital)
        if enable_dominant_roll is not None:
            backtest["enable_dominant_roll"] = bool(enable_dominant_roll)
        # 防御：只保留目标 dataclass 已知字段，避免未来字段漂移导致无法重建
        account = {k: v for k, v in account.items() if k in {f.name for f in fields(AccountConfig)}}
        backtest = {k: v for k, v in backtest.items() if k in {f.name for f in fields(_BT)}}
        risk = {k: v for k, v in risk.items() if k in {f.name for f in fields(RiskConfig)}}
        if seed is None:
            seed = getattr(getattr(cfg, "evolution", None), "seed", None)
        return cls(
            strategy_name=str(strategy_name),
            strategy_params=_copy_dict(strategy_params),
            symbol=str(symbol),
            start=str(start),
            end=str(end),
            period=str(period),
            warmup=int(warmup),
            account_params=account,
            backtest_params=backtest,
            risk_params=risk,
            seed=None if seed is None else int(seed),
            notes=str(notes or ""),
        )

    @classmethod
    def from_snapshot(cls, snap: Mapping[str, Any]) -> "BacktestConfig":
        """从 `params_snapshot()` 产出的字典还原（用于按 run_id 复跑）。"""
        if not isinstance(snap, Mapping):
            raise TypeError("BacktestConfig 快照必须是 dict")
        strategy = snap.get("strategy") or {}
        data = snap.get("data") or {}
        return cls(
            schema_version=int(snap.get("schema_version", SNAPSHOT_SCHEMA_VERSION)),
            notes=str(snap.get("notes", "")),
            strategy_name=str(strategy.get("name", "trend_following")),
            strategy_params=_copy_dict(strategy.get("params")),
            symbol=str(data.get("symbol", "")),
            start=str(data.get("start", "")),
            end=str(data.get("end", "")),
            period=str(data.get("period", "D")),
            warmup=int(data.get("warmup", 0)),
            account_params=_copy_dict(snap.get(_ACCOUNT_SECTION)),
            backtest_params=_copy_dict(snap.get(_BACKTEST_SECTION)),
            risk_params=_copy_dict(snap.get(_RISK_SECTION)),
            seed=snap.get("seed"),
        )

    # ------------------------------------------------------------------
    # 派生 / 只读视图
    # ------------------------------------------------------------------
    @property
    def initial_capital(self) -> float:
        return float(self.account_params.get("initial_capital", 0.0))

    @property
    def margin_rate(self) -> float:
        return float(self.account_params.get("margin_rate", 0.0))

    @property
    def fill_mode(self) -> str:
        return str(self.backtest_params.get("fill_mode", "next_open"))

    @property
    def enable_dominant_roll(self) -> bool:
        return bool(self.backtest_params.get("enable_dominant_roll", False))

    @property
    def enable_roll_cost(self) -> bool:
        return bool(self.backtest_params.get("enable_roll_cost", True))

    def with_overrides(self, **overrides: Any) -> "BacktestConfig":
        """生成变体（参数扫描 / 多品种批量时用），nested 段按键合并。"""
        strategy_params = overrides.pop("strategy_params", None)
        account_over = overrides.pop("account_params", None) or {}
        backtest_over = overrides.pop("backtest_params", None) or {}
        risk_over = overrides.pop("risk_params", None) or {}
        new_strategy = (
            self.strategy_params if strategy_params is None else _copy_dict(strategy_params)
        )
        new_account = dict(self.account_params, **dict(account_over))
        new_backtest = dict(self.backtest_params, **dict(backtest_over))
        new_risk = dict(self.risk_params, **dict(risk_over))
        merged = dict(
            strategy_params=new_strategy,
            account_params=new_account,
            backtest_params=new_backtest,
            risk_params=new_risk,
            **overrides,
        )
        return replace(self, **merged)

    # ------------------------------------------------------------------
    # 序列化
    # ------------------------------------------------------------------
    def params_snapshot(self) -> Dict[str, Any]:
        """完整参数快照（落库/导出/复跑的唯一依据）。"""
        return {
            "schema_version": int(self.schema_version),
            "notes": self.notes,
            "strategy": {"name": self.strategy_name, "params": dict(self.strategy_params)},
            "data": {
                "symbol": self.symbol,
                "start": self.start,
                "end": self.end,
                "period": self.period,
                "warmup": int(self.warmup),
            },
            _ACCOUNT_SECTION: dict(self.account_params),
            _BACKTEST_SECTION: dict(self.backtest_params),
            _RISK_SECTION: dict(self.risk_params),
            "seed": self.seed,
        }

    def params_json(self) -> str:
        """规范化 JSON 文本（键排序，保证同参数同文本）。"""
        return _canonical_json(self.params_snapshot())

    def params_hash(self) -> str:
        """参数指纹：sha1(规范化 JSON) 前 16 位。"""
        return hashlib.sha1(self.params_json().encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------------
    # 重建全局配置
    # ------------------------------------------------------------------
    def to_settings(self) -> Any:
        """按快照重建 `Config`，供回测引擎使用。

        只重建 account / risk / backtest 三段；storage/ui/evolution 与本次
        回测无关，保持默认值（种子单独记录在 `seed`）。
        """
        from ..config.settings import (
            AccountConfig,
            BacktestConfig as _BT,
            Config,
            RiskConfig,
        )

        cfg = Config()
        cfg.account = _filtered(AccountConfig, self.account_params)
        cfg.risk = _filtered(RiskConfig, self.risk_params)
        cfg.backtest = _filtered(_BT, self.backtest_params)
        return cfg


__all__ = ["BacktestConfig", "SNAPSHOT_SCHEMA_VERSION"]
