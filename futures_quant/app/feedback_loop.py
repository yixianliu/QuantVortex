"""反馈闭环模块：从历史回测数据中挖掘有效参数模式，自适应指导下一轮进化/优化。

核心职责：
    ① 历史参数聚类：统计 backtest_runs + evolve_history 里同品种盈利策略的参数分布，
       找出「哪些参数档位 / 因子在该品种上更容易盈利」；
    ② 基因空间自适应：不直接修改硬编码的 PARAM_SPACE，而是输出一份
       「推荐权重分布」字典，指导进化编排器在生成初始种群 / 变异时
       更倾向采样高盈利概率的档位；
    ③ 进化建议报告：给 GUI 展示用的中文摘要——当前品种的盈利因子 Top-K、
       关键参数推荐区间、下一轮进化建议种子池大小。

设计要点：
    - 只读分析：本模块**只读不写**任何业务数据，所有产出是建议/权重字典，
      由调用方决定是否采纳；
    - 不修改硬编码 PARAM_SPACE 的运行时值，避免影响现有进化路径；
    - 聚类采用「按指标分位 + 因子/参数独立聚类」的简单策略，不引入 sklearn。
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ..storage.backtest_store import BacktestStore, get_backtest_store
from ..storage.evolution_store import EvolutionStore, get_evolution_store
from ..strategy.auto_evolve import (
    PROFIT_RULES,
    gene_signature,
    load_profitable,
)

logger = logging.getLogger(__name__)

# 盈利判定标准（与 auto_evolve.PROFIT_RULES 保持一致，独立复制避免耦合）
# 关键：反馈闭环只关心 IS 段表现，OOS 验证由进化编排器负责
_PROFIT_THRESHOLDS = {
    "sharpe": 0.3,
    "total_return": 0.02,
    "max_drawdown": 0.35,
    "num_closing_trades": 6,
}


class FeedbackLoop:
    """反馈闭环：分析历史、输出建议。

    参数:
        backtest_store: BacktestStore 实例。None 时用 get_backtest_store() 单例。
        evolution_store: EvolutionStore 实例。None 时用 get_evolution_store() 单例。
    """

    def __init__(
        self,
        backtest_store: Optional[BacktestStore] = None,
        evolution_store: Optional[EvolutionStore] = None,
    ) -> None:
        self.bt_store = backtest_store or get_backtest_store()
        self.ev_store = evolution_store or get_evolution_store()

    # ------------------------------------------------------------------
    # 1) 数据收集
    # ------------------------------------------------------------------
    def collect_symbol_history(self, symbol: str, limit: int = 200) -> Dict[str, Any]:
        """收集指定品种的所有历史回测结果（from backtest_runs + evolve_history + 盈利库）。

        返回:
            {
                "backtest_runs": list[dict],      # 独立回测运行
                "evolution_history": list[dict],   # 进化历史（逐代最优）
                "profitable_store": list[dict],    # 盈利策略库条目
                "total_count": int,
            }
        """
        runs: List[Dict[str, Any]] = []
        ev_hist: List[Dict[str, Any]] = []
        profitable: List[Dict[str, Any]] = []

        try:
            # backtest_runs：参数快照 → 策略名/参数
            for row in self.bt_store.recent_runs(limit=limit * 2, symbol=symbol)[:limit]:
                params_snap = {}
                try:
                    params_snap = json.loads(row.get("params_json") or "{}")
                except Exception:
                    pass
                strategy = (
                    (params_snap.get("strategy") or {}) if isinstance(params_snap, dict) else {}
                )
                metrics = {}
                try:
                    metrics = json.loads(row.get("metrics_json") or "{}")
                except Exception:
                    pass
                runs.append(
                    {
                        "source": "backtest_run",
                        "run_id": row.get("run_id"),
                        "strategy_name": strategy.get("name") or row.get("strategy_name"),
                        "params": strategy.get("params") or {},
                        "metrics": metrics,
                        "created_at": row.get("created_at"),
                    }
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("收集 backtest_runs 失败：%s", e)

        try:
            # evolve_history：进化历史逐代最优
            for row in self.bt_store.recent_history(limit=limit):
                if row.get("symbol") and symbol and row["symbol"] != symbol:
                    continue
                gene = {}
                try:
                    gene = json.loads(row.get("gene_json") or "{}")
                except Exception:
                    pass
                metrics = {}
                try:
                    metrics = json.loads(row.get("metrics_json") or "{}")
                except Exception:
                    pass
                ev_hist.append(
                    {
                        "source": "evolve_history",
                        "id": row.get("id"),
                        "gene": gene,
                        "metrics": metrics,
                        "created_at": row.get("ts"),
                    }
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("收集 evolve_history 失败：%s", e)

        try:
            for s in load_profitable(limit=limit, sort_by="fitness"):
                if s.get("symbol") and symbol and s["symbol"] != symbol:
                    continue
                profitable.append(s)
        except Exception as e:  # noqa: BLE001
            logger.warning("收集盈利库失败：%s", e)

        return {
            "backtest_runs": runs,
            "evolution_history": ev_hist,
            "profitable_store": profitable,
            "total_count": len(runs) + len(ev_hist) + len(profitable),
        }

    # ------------------------------------------------------------------
    # 2) 参数聚类 & 盈利因子挖掘
    # ------------------------------------------------------------------
    def analyze(
        self,
        symbol: str,
        *,
        min_samples: int = 10,
    ) -> Dict[str, Any]:
        """完整分析流水线：收集 → 聚类 → 建议。

        参数:
            symbol: 合约代码
            min_samples: 有效样本数阈值，低于此值返回空建议（避免小样本幻觉）

        返回:
            {
                "symbol": str,
                "sample_count": int,
                "has_enough_data": bool,
                "factor_frequency": dict,     # 各因子出现次数
                "factor_profit_rate": dict,   # 各因子的盈利占比
                "parameter_clusters": dict,   # 关键参数推荐区间
                "suggested_seed_size": int,   # 建议种子池大小
                "summary": str,               # 中文摘要
                "timestamp": str,
            }
        """
        collected = self.collect_symbol_history(symbol)
        samples: List[Dict[str, Any]] = []

        # 把所有来源统一格式化为 {factor_name, params, metrics, profitable}
        for src in collected["evolution_history"]:
            gene = src.get("gene") or {}
            leaf_factors, leaf_params = self._extract_leaf_factors(gene)
            metrics = src.get("metrics") or {}
            profitable = self._is_profitable_sample(metrics)
            samples.append(
                {
                    "factors": leaf_factors,
                    "params": leaf_params,
                    "metrics": metrics,
                    "profitable": profitable,
                    "source": src.get("source"),
                }
            )

        for src in collected["profitable_store"]:
            gene = src.get("gene") or {}
            leaf_factors, leaf_params = self._extract_leaf_factors(gene)
            metrics = src.get("metrics") or {}
            samples.append(
                {
                    "factors": leaf_factors,
                    "params": leaf_params,
                    "metrics": metrics,
                    "profitable": True,  # 盈利库条目必然是盈利的
                    "source": "profitable_store",
                }
            )

        factor_freq: Counter = Counter()
        factor_profit: Counter = Counter()
        factor_total: Counter = Counter()
        # 因子 → 参数键 → [盈利档位列表, 非盈利档位列表]
        param_buckets: Dict[str, Dict[str, Tuple[Counter, Counter]]] = defaultdict(dict)

        for s in samples:
            for f in s["factors"]:
                factor_freq[f] += 1
                factor_total[f] += 1
                if s["profitable"]:
                    factor_profit[f] += 1
                # 参数分桶
                params_for_f = s["params"].get(f, {})
                if f not in param_buckets:
                    param_buckets[f] = {}
                for pk, pv in params_for_f.items():
                    if pk not in param_buckets[f]:
                        param_buckets[f][pk] = (Counter(), Counter())
                    if s["profitable"]:
                        param_buckets[f][pk][0][str(pv)] += 1
                    else:
                        param_buckets[f][pk][1][str(pv)] += 1

        factor_profit_rate: Dict[str, float] = {}
        for f, total in factor_total.items():
            factor_profit_rate[f] = (factor_profit[f] / total) if total > 0 else 0.0

        # 参数推荐区间：盈利档位显著多于非盈利档位的参数值
        parameter_clusters: Dict[str, Dict[str, List[Any]]] = {}
        for f, pmap in param_buckets.items():
            f_recommend: Dict[str, List[Any]] = {}
            for pk, (prof_vals, nonprof_vals) in pmap.items():
                if not prof_vals and not nonprof_vals:
                    continue
                # 盈利档位总数
                prof_total = sum(prof_vals.values())
                nonprof_total = sum(nonprof_vals.values())
                if prof_total < 2:
                    continue  # 盈利样本太少，不给建议
                # 盈利档位 Top-3
                top_prof = prof_vals.most_common(3)
                # 只保留盈利显著高于非盈利的档位（盈利数 ≥ 非盈利数 × 1.5 或 ≥ 2）
                recommended = []
                for val, cnt in top_prof:
                    non_cnt = nonprof_vals.get(val, 0)
                    if cnt >= non_cnt * 1.5 and cnt >= 2:
                        # 尝试把字符串转回数值
                        try:
                            numeric = int(val)
                            recommended.append(numeric)
                        except ValueError:
                            try:
                                recommended.append(float(val))
                            except ValueError:
                                recommended.append(val)
                if recommended:
                    f_recommend[pk] = recommended
            if f_recommend:
                parameter_clusters[f] = f_recommend

        # 建议种子池大小：盈利样本 × 3，但至少 6、最多 24
        profit_sample_count = sum(1 for s in samples if s["profitable"])
        suggested_seed = max(6, min(24, profit_sample_count * 3))

        has_enough = len(samples) >= min_samples
        summary = self._build_summary(
            symbol,
            len(samples),
            factor_freq,
            factor_profit_rate,
            parameter_clusters,
            suggested_seed,
            has_enough,
        )

        return {
            "symbol": symbol,
            "sample_count": len(samples),
            "has_enough_data": has_enough,
            "factor_frequency": dict(factor_freq),
            "factor_profit_rate": factor_profit_rate,
            "parameter_clusters": parameter_clusters,
            "suggested_seed_size": suggested_seed,
            "summary": summary,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_leaf_factors(gene: Dict[str, Any]) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
        """递归遍历树形基因，提取所有叶子因子名与对应参数。

        返回:
            ([factor_name, ...], {factor_name: {param_key: value}})
        """
        if not gene or not isinstance(gene, dict):
            return [], {}

        # 兼容扁平化基因（老版本格式）
        if gene.get("type") not in ("factor", "op"):
            entry = gene.get("entry") or gene.get("name")
            if entry:
                return [entry], {entry: dict(gene.get("params") or {})}
            return [], {}

        factors: List[str] = []
        params_by_factor: Dict[str, Dict[str, Any]] = {}

        def _walk(node: Dict[str, Any]) -> None:
            if not isinstance(node, dict):
                return
            if node.get("type") == "factor":
                name = node.get("name")
                if name:
                    factors.append(name)
                    params_by_factor[name] = dict(node.get("params") or {})
                return
            if node.get("type") == "op":
                for child in (node.get("left"), node.get("right")):
                    _walk(child)

        _walk(gene)
        return factors, params_by_factor

    @staticmethod
    def _is_profitable_sample(metrics: Dict[str, Any]) -> bool:
        """按阈值判定单次回测是否盈利（与 auto_evolve 保持一致）。"""
        if not metrics:
            return False
        if (metrics.get("sharpe") or 0) < _PROFIT_THRESHOLDS["sharpe"]:
            return False
        if (metrics.get("total_return") or 0) <= _PROFIT_THRESHOLDS["total_return"]:
            return False
        if (metrics.get("max_drawdown") or 1) > _PROFIT_THRESHOLDS["max_drawdown"]:
            return False
        return True

    @staticmethod
    def _build_summary(
        symbol: str,
        sample_count: int,
        factor_freq: Counter,
        factor_profit_rate: Dict[str, float],
        parameter_clusters: Dict[str, Dict[str, List[Any]]],
        suggested_seed: int,
        has_enough: bool,
    ) -> str:
        """生成中文摘要，供 GUI 直接展示。"""
        if not has_enough:
            return (
                f"反馈闭环 · {symbol} · 样本不足（当前 {sample_count} 条，需 ≥ 10 条）· "
                f"建议先运行更多进化/盈利策略"
            )

        # 盈利因子 Top-3
        sorted_factors = sorted(factor_profit_rate.items(), key=lambda x: x[1], reverse=True)[:3]
        factor_parts = [f"{f}({rate*100:.0f}%)" for f, rate in sorted_factors]

        # 参数推荐
        param_parts: List[str] = []
        for f, pmap in list(parameter_clusters.items())[:3]:
            kvs = []
            for pk, vals in pmap.items():
                kvs.append(f"{pk}∈{vals}")
            param_parts.append(f"{f}({', '.join(kvs)})")

        parts = [
            f"反馈闭环 · {symbol} · 样本 {sample_count} 条",
            f"高盈利因子：{', '.join(factor_parts) if factor_parts else '暂无'}",
        ]
        if param_parts:
            parts.append(f"推荐参数：{'; '.join(param_parts)}")
        parts.append(f"建议种子池大小：{suggested_seed}")

        return " | ".join(parts)


def get_feedback_loop() -> FeedbackLoop:
    """便捷工厂。"""
    return FeedbackLoop()


__all__ = ["FeedbackLoop", "get_feedback_loop"]
