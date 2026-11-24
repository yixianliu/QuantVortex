"""回测服务：封装回测引擎，提供简单易用的接口。

UI 层只需调用 run_backtest(symbol, start, end, period, strategy_cfg) 获得结果，
无需直接处理 Backtester、TradingEngine、数据源等细节。

M1-03（2026-10-01）：策略注册表统一化
    - `run_backtest_with_params()` 删除 5 层 if/elif 白名单，改为查
      `futures_quant.strategy.STRATEGY_REGISTRY`；
    - 新增 `run_backtest_with_gene()`：把「基因→策略」的构造路径也纳入
      本服务，使 EvolutionEngine 的评估链路与手动回测共享同一入口（消除
      平行路径）。

第 3 期（回测规模化 + 参数维度 + 可追溯）：
    - 所有回测入口（含基因）统一走 `backtest.runner.execute`，并显式构造
      `BacktestConfig` 参数快照；
    - 返回结果新增 run_id / data_fingerprint / params_json / seed / 摘要哈希 /
      代码版本等追溯字段（纯追加，不改变原字段语义）；
    - 新增 `run_backtest_with_config()`、`persist_result()`、`replay()`、
      `export_result()`，供 CLI 与后续 GUI「导出/复跑」按钮使用。
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from futures_quant.backtest import export as _export
from futures_quant.backtest import runner as _runner
from futures_quant.backtest.run_config import BacktestConfig
from futures_quant.config.settings import Config
from futures_quant.data.base import DataFeed
from futures_quant.strategy import (
    STRATEGY_REGISTRY,
    StrategyBase,
    get_strategy_class,
    list_strategies,
)

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class BacktestService:
    def __init__(self, config: Config, feed: DataFeed) -> None:
        self.config = config
        self.feed = feed

    # ---------- 内部工具 ----------
    @staticmethod
    def _describe_strategy(strategy: StrategyBase) -> tuple:
        """把已实例化的策略对象还原成「注册名 + 参数」，用于参数快照。

        注意：快照只记录可序列化的注册名与参数；对象本身不落库。
        """
        name = type(strategy).__name__
        if name == "GeneStrategy":
            gene = getattr(strategy, "gene", None) or {}
            return "gene", {"gene": dict(gene)}
        registry_name = "trend_following"
        for key, cls in STRATEGY_REGISTRY.items():
            if cls is type(strategy):
                registry_name = key
                break
        params = dict(getattr(strategy, "params", {}) or {})
        # 只记录「非默认值」会让快照不完整，因此这里保留全部生效参数
        return registry_name, params

    def build_config(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "1m",
        warmup: int = 0,
        strategy_name: str = "trend_following",
        strategy_params: Optional[Dict[str, Any]] = None,
        use_dominant_roll: Optional[bool] = None,
        initial_capital: Optional[float] = None,
        notes: str = "",
    ) -> BacktestConfig:
        """构造一次回测的完整参数快照（所有入口共用，杜绝隐式默认值）。"""
        return BacktestConfig.from_settings(
            self.config,
            symbol=symbol,
            start=start,
            end=end,
            period=period,
            warmup=warmup,
            strategy_name=strategy_name,
            strategy_params=strategy_params,
            initial_capital=initial_capital,
            enable_dominant_roll=use_dominant_roll,
            notes=notes,
        )

    # ---------- 公共 API ----------
    def run_backtest(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "1m",
        warmup: int = 0,
        strategy: Optional[StrategyBase] = None,
        generate_report: bool = True,
        should_abort: Optional[Any] = None,
        use_dominant_roll: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """执行一次回测并返回结果字典。

        参数:
            symbol: 合约代码，如 "rb.SHFE"
            start: 起始日期字符串，格式 "YYYY-MM-DD"
            end: 结束日期字符串，格式 "YYYY-MM-DD"
            period: K线周期，默认 "1m"
            warmup: 预热根数，默认 0
            strategy: 已实例化的策略对象；若为 None，则使用默认的 TrendFollowing（均线）。
            generate_report: 是否生成HTML报告，默认 True
            should_abort: 可选取消回调（无参、返回 True 表示中止）。透传给
                回测内核既有的协作式中断点，用于界面「取消」按钮；默认 None
                时行为与历史完全一致。
            use_dominant_roll: 第 2 期 P0-3：是否用真实主力换月日替换「自然月近似」。
                None 时读取 ``config.backtest.enable_dominant_roll``（默认 False，
                保证既有锚点逐位不变）。开启后若主力链缺失/超时，抛
                ``DominantChainError`` 显式报错，绝不静默退回自然月近似。
        返回:
            包含 metrics、equity_curve、trades 和 report（可选）的字典，
            以及第 3 期新增的 run_id / data_fingerprint / params_json 等追溯字段。
        """
        if strategy is None:
            strategy = get_strategy_class("trend_following")(symbol=symbol)
            strategy_name, strategy_params = "trend_following", {}
        else:
            strategy_name, strategy_params = self._describe_strategy(strategy)

        cfg = self.build_config(
            symbol,
            start,
            end,
            period=period,
            warmup=warmup,
            strategy_name=strategy_name,
            strategy_params=strategy_params,
            use_dominant_roll=use_dominant_roll,
        )

        report = None
        if generate_report:
            outdir = os.path.join(_ROOT, "data", "backtest_reports")
            os.makedirs(outdir, exist_ok=True)
            report = (outdir, f"bt_{symbol.replace('.', '_')}_{period}")

        result = _runner.execute(
            cfg,
            self.feed,
            should_abort=should_abort,
            strategy=strategy,
            report=report,
        )
        # 保持历史返回键集合不变（新增键为纯追加）
        return {
            "metrics": result["metrics"],
            "equity_curve": result["equity_curve"],
            "trades": result["trades"],
            "report": result.get("report"),
            "data_source": result.get("data_source", "unknown"),
            "is_synthetic": result.get("is_synthetic", False),
            "is_stale": result.get("is_stale", False),
            "as_of": result.get("as_of"),
            "data_note": result.get("data_note", ""),
            "roll_mode": result.get("roll_mode", "monthly_approx"),
            "roll_schedule_stats": result.get("roll_schedule_stats", {}),
            "roll_events": result.get("roll_events", []),
            "roll_cost_basis": result.get("roll_cost_basis", "none"),
            "roll_spread_reported": result.get("roll_spread_reported", 0.0),
            "total_roll_cost": result.get("total_roll_cost", 0.0),
            # ---- 第 3 期追溯字段（GUI 期可直接展示/导出）----
            "run_id": result.get("run_id"),
            "params_json": result.get("params_json"),
            "params_hash": result.get("params_hash"),
            "params_snapshot": result.get("params_snapshot"),
            "seed": result.get("seed"),
            "data_fingerprint": result.get("data_fingerprint"),
            "data_rows": result.get("data_rows"),
            "data_first": result.get("data_first"),
            "data_last": result.get("data_last"),
            "trades_digest": result.get("trades_digest"),
            "equity_digest": result.get("equity_digest"),
            "result_hash": result.get("result_hash"),
            "code_version": result.get("code_version"),
            "code_dirty": result.get("code_dirty"),
            "package_version": result.get("package_version"),
            "duration_ms": result.get("duration_ms"),
        }

    def run_backtest_with_params(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "1m",
        warmup: int = 0,
        strategy_name: str = "trend_following",
        strategy_params: Optional[Dict[str, Any]] = None,
        generate_report: bool = True,
    ) -> Dict[str, Any]:
        """根据策略名称和参数运行回测。

        M1-03：策略名走 `STRATEGY_REGISTRY`；未知名字抛 ``ValueError``。
        """
        strategy_params = strategy_params or {}
        cls = get_strategy_class(strategy_name)
        strategy = cls(symbol=symbol, params=strategy_params)
        return self.run_backtest(symbol, start, end, period, warmup, strategy, generate_report)

    def run_backtest_with_gene(
        self,
        symbol: str,
        start: str,
        end: str,
        gene: Dict[str, Any],
        period: str = "1m",
        warmup: int = 60,
        generate_report: bool = False,
    ) -> Dict[str, Any]:
        """按基因执行回测（M1-03），共享同一执行器与参数快照。"""
        from futures_quant.strategy.auto_evolve import GeneStrategy

        strategy = GeneStrategy(symbol, gene)
        return self.run_backtest(
            symbol,
            start,
            end,
            period=period,
            warmup=warmup,
            strategy=strategy,
            generate_report=generate_report,
        )

    # ---------- 第 3 期：配置化 / 落库 / 复跑 / 导出 ----------
    def run_backtest_with_config(
        self,
        cfg: BacktestConfig,
        *,
        generate_report: bool = False,
        persist: bool = False,
        store: Optional[Any] = None,
        should_abort: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """按完整参数快照执行回测（参数扫描与复跑脚本的入口）。"""
        report = None
        if generate_report:
            outdir = os.path.join(_ROOT, "data", "backtest_reports")
            os.makedirs(outdir, exist_ok=True)
            report = (outdir, f"bt_{cfg.symbol.replace('.', '_')}_{cfg.period}")
        result = _runner.execute(cfg, self.feed, should_abort=should_abort, report=report)
        if persist:
            self.persist_result(result, store=store)
        return result

    def persist_result(self, result: Dict[str, Any], store: Optional[Any] = None) -> Optional[int]:
        """把一次回测的 KPI + 参数快照 + 指纹写入 `backtest_runs`。"""
        if store is None:
            from futures_quant.storage.backtest_store import get_backtest_store

            store = get_backtest_store()
        return store.save_run(_runner.record_from_result(result))

    def replay(
        self, run_id: str, store: Optional[Any] = None, feed: Optional[Any] = None
    ) -> Dict[str, Any]:
        """按 run_id 复跑并校验一致性（数据/参数/结果摘要）。"""
        if store is None:
            from futures_quant.storage.backtest_store import get_backtest_store

            store = get_backtest_store()
        return _runner.replay_run(store, run_id, feed or self.feed)

    def export_result(
        self, result: Dict[str, Any], outdir: str, prefix: Optional[str] = None
    ) -> Dict[str, str]:
        """导出 KPI/成交/曲线/完整 JSON（含参数快照与数据指纹）。"""
        return _export.export_result(result, outdir, prefix)


__all__ = ["BacktestService", "list_strategies"]
