"""配置层。

从 JSON 文件加载系统配置；若文件不存在则写入默认配置。
所有模块通过 Config 对象读取参数，避免硬编码。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class AccountConfig:
    """账户配置：保证金率、手续费、杠杆等账户级回测参数。"""

    initial_capital: float = 1_000_000.0
    margin_rate: float = 0.10  # 保证金率（= 1 / leverage）
    leverage: float = 10.0  # 杠杆倍数（与 margin_rate 互为推导，优先用 leverage）
    multiplier: float = 10.0  # 合约乘数（每手对应标的单位数，如 rb=10, IF=300）
    commission_per_lot: float = 3.0  # 每手手续费（元/手）
    close_today_ratio: float = 0.5  # 平今仓手续费折扣（期货 T+0 平今通常减半或免收）


@dataclass
class RiskConfig:
    """风险配置：单笔/总仓位上限、最大回撤、保证金预警等风控参数。"""

    max_single_loss: float = 5_000.0  # 单笔最大亏损
    max_daily_loss: float = 30_000.0  # 单日最大亏损
    max_drawdown: float = 0.20  # 总资金最大回撤阈值
    max_position_per_symbol: int = 50  # 单品种最大持仓手数
    max_total_position_ratio: float = 0.80  # 总仓位占用上限（占权益）
    max_order_qty: int = 100  # 单笔下单数量上限
    non_trading_hours_block: bool = True  # 非交易时段禁止下单
    margin_warn_ratio: float = 0.80  # 保证金占用率预警线（占权益）
    margin_halt_ratio: float = 0.95  # 保证金占用率强平/停止开仓线（占权益）
    strict_mode: bool = True  # 是否启用严格风控模式（用于进化期）
    risk_trigger_threshold: int = 0  # 风控触发次数阈值，超过此值视为不盈利


@dataclass
class BacktestConfig:
    """回测配置。"""

    slippage: float = 1.0  # 滑点（最小变动价位个数；slip_mode=fixed 时生效）
    fill_mode: str = "next_open"  # 回测撮合：next_open（防未来函数）
    start_cash: float = 1_000_000.0
    slip_mode: str = "fixed"  # 滑点模式：fixed（tick 数）/ ratio（比例）/ atr（波动率自适应）
    slip_ratio: float = 0.0  # 比例滑点：成交价 × slip_ratio（slip_mode=ratio）
    slip_atr_k: float = 0.5  # 波动率自适应：slip = k × ATR / price × tick（slip_mode=atr）
    atr_window: int = 14  # ATR 平滑窗口（slip_mode=atr）
    limit_up_pct: float = 0.04  # M3.4 正常涨跌停幅度（如 4%）
    limit_down_pct: float = 0.04  # M3.4 正常跌停幅度
    limit_expand_step: float = 0.02  # 扩板步进（⚠️ 状态机未启用，仅保留配置）
    limit_max_level: int = 2  # 最大扩板天数（⚠️ 未启用）
    enable_roll_cost: bool = True  # 第二轮 P1-1：是否计入移仓换月成本（关闭可做对照）
    pending_expire_bars: int = 5  # 第二轮 P1-5：挂单最多存活的同品种 K 线根数
    # 第 2 期 P0-3：真实主力换月（默认关闭，保证既有回测锚点逐位不变）
    # 开启后由 data/dominant_chain.build_roll_schedule 生成真实换月日/手数，
    # 链数据缺失或超时会显式报错，不会静默退回自然月近似。
    enable_dominant_roll: bool = False
    # 换月价差口径：auto（单月合约计费、主力连续只报告）/ charge / report / off
    roll_spread_mode: str = "auto"


@dataclass
class EvolutionConfig:
    """进化引擎配置：可复现性种子与终止条件（M2-08 / M2-09）。

    seed 固定默认值使「同 seed 重跑」可复现；max_generations/patience
    为终止条件；target_fitness 为 None 表示不设目标适应度上限。
    """

    seed: int = 20240921  # 随机种子（M2-09 可复现性；默认 20240921）
    max_generations: int = 200  # 最大进化代数（M2-08）
    patience: int = 30  # 连续无改进代数上限，达到即停止（M2-08）
    target_fitness: Optional[float] = None  # 目标适应度，达到即停止；None=不限（M2-08）


@dataclass
class UIConfig:
    """UI 配置：主题、默认周期等界面偏好。"""

    theme: str = "light"  # dark / light（默认浅色主题）


@dataclass
class StorageConfig:
    """存储配置：选择存储后端（SQLite / Postgres）及连接参数。"""

    backend: str = "sqlite"  # sqlite（默认）| postgres
    sqlite_path: str = "data/futures_quant.db"
    # 生产 / 时序后端连接参数（backend=postgres 时生效）
    pg_host: str = "127.0.0.1"
    pg_port: int = 5432
    pg_db: str = "futures"
    pg_user: str = "postgres"
    pg_password: str = ""
    pg_timescale: bool = True  # 用 TimescaleDB 超表存 K 线 / 资金曲线


@dataclass
class Config:
    """配置相关对象。"""

    account: AccountConfig = field(default_factory=AccountConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    evolution: EvolutionConfig = field(default_factory=EvolutionConfig)
    data_path: str = "data"

    def to_dict(self) -> dict:
        """处理todict。

        返回:
            dict"""
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        """处理fromdict。

        参数:
            d: dict

        返回:
            'Config'"""
        # 容错：仅取各段 dataclass 已声明的字段，忽略配置漂移引入的未知键
        # （如 ui.font_scale），避免 UIConfig(**d.get("ui", {})) 抛 TypeError。
        return cls(
            account=AccountConfig(**cls._filter_fields(AccountConfig, d.get("account", {}))),
            risk=RiskConfig(**cls._filter_fields(RiskConfig, d.get("risk", {}))),
            backtest=BacktestConfig(**cls._filter_fields(BacktestConfig, d.get("backtest", {}))),
            ui=UIConfig(**cls._filter_fields(UIConfig, d.get("ui", {}))),
            storage=StorageConfig(**cls._filter_fields(StorageConfig, d.get("storage", {}))),
            evolution=EvolutionConfig(**cls._filter_fields(EvolutionConfig, d.get("evolution", {}))),
            data_path=d.get("data_path", "data"),
        )

    @staticmethod
    def _filter_fields(datacls, raw: dict) -> dict:
        """仅保留 datacls 已声明的字段，容忍配置漂移引入的多余键。"""
        if not isinstance(raw, dict):
            return {}
        known = {f.name for f in datacls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return {k: v for k, v in raw.items() if k in known}

    def save(self, path: str) -> None:
        """保存相关对象。

        参数:
            path: str"""
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: str) -> "Config":
        """加载相关对象。

        参数:
            path: str

        返回:
            'Config'"""
        if not os.path.exists(path):
            cfg = cls()
            cfg.save(path)
            return cfg
        with open(path, "r", encoding="utf-8") as f:
            return cls.from_dict(json.load(f))
