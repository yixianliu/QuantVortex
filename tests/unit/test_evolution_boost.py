"""单元测试：进化增强器 EvolutionBooster。

全部离线，通过 mock FeedbackLoop / EvolutionOrchestrator / load_profitable 等外部依赖，
验证：
1. suggestion_to_seed_genes：空输入、样本不足、正常 Top-5 因子 → 种子基因
2. manual_backtest_to_seed：盈利阈值未达跳过、GeneStrategy 正常转基因、非基因策略跳过
3. EvolutionBooster.feed_feedback_loop：正常 analyze / analyze 异常兜底 / fb 不可用兜底
4. EvolutionBooster.collect_all_boost_seeds：FeedbackLoop + 盈利库去重、symbol 过滤
5. EvolutionBooster.run_enhanced_evolve：boost 种子注入 orchestrator、finally 恢复、
   异常兜底 result 默认值
6. EvolutionBooster.suggest_dashboard：正常 / analyze 异常 / 盈利库异常
"""
from __future__ import annotations

import os
import random
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from futures_quant.app.evolution_boost import (
    EvolutionBooster,
    get_evolution_booster,
    grid_search_best_to_seed,
    manual_backtest_to_seed,
    suggestion_to_seed_genes,
)
from futures_quant.strategy.auto_evolve import gene_signature


# ---------------------------------------------------------------------------
# 测试 1：suggestion_to_seed_genes
# ---------------------------------------------------------------------------
class TestSuggestionToSeedGenes(unittest.TestCase):
    """FeedbackLoop 输出 → 种子基因转换逻辑。"""

    def test_empty_input_returns_empty(self):
        """空 dict → 空列表。"""
        self.assertEqual(suggestion_to_seed_genes({}), [])
        self.assertEqual(suggestion_to_seed_genes({"has_enough_data": False}), [])

    def test_sample_insufficient_returns_empty(self):
        """has_enough_data=False → 空列表。"""
        suggestion = {
            "has_enough_data": False,
            "factor_profit_rate": {"ma_cross": 0.6},
        }
        self.assertEqual(suggestion_to_seed_genes(suggestion), [])

    def test_unknown_factor_filtered_out(self):
        """已知因子外的因子名被过滤。"""
        suggestion = {
            "has_enough_data": True,
            "factor_profit_rate": {"unknown_xyz": 0.9, "ma_cross": 0.3},
            "parameter_clusters": {"unknown_xyz": {}},
        }
        seeds = suggestion_to_seed_genes(suggestion)
        # unknown_xyz 被过滤 → 只有 ma_cross
        names = [g["name"] for g in seeds]
        self.assertIn("ma_cross", names)
        self.assertNotIn("unknown_xyz", names)

    def test_normal_input_produces_seeds(self):
        """正常 suggestion 输出有效种子基因。"""
        suggestion = {
            "has_enough_data": True,
            "factor_profit_rate": {"ma_cross": 0.6, "rsi_reversal": 0.4},
            "parameter_clusters": {
                "ma_cross": {"fast": [5, 7, 10], "slow": [20, 30, 40]},
            },
        }
        seeds = suggestion_to_seed_genes(suggestion)
        self.assertGreaterEqual(len(seeds), 1)
        for g in seeds:
            self.assertEqual(g["type"], "factor")
            self.assertIn(g["name"], ("ma_cross", "rsi_reversal"))
            # 参数取中位数：fast 应是 7，slow 应是 30
            if g["name"] == "ma_cross":
                self.assertEqual(g["params"]["fast"], 7)
                self.assertEqual(g["params"]["slow"], 30)

    def test_max_cap_at_8(self):
        """超过 5 个因子时，种子数上限 8。"""
        big = {
            "has_enough_data": True,
            "factor_profit_rate": {
                f"f{i}": round(1.0 - i * 0.1, 2) for i in range(20)
            },
            "parameter_clusters": {
                f"f{i}": {"p": [1, 2, 3]} for i in range(20)
            },
        }
        seeds = suggestion_to_seed_genes(big)
        self.assertLessEqual(len(seeds), 8)

    def test_missing_param_cluster_falls_back_to_param_space(self):
        """M7.5：parameter_clusters 未覆盖的因子（如 price_channel 无推荐档位）
        应从 PARAM_SPACE 取中位数档位兜底，保证种子基因 params 非空，避免
        GeneStrategy 无入场信号 → 回测收益全 0。"""
        suggestion = {
            "has_enough_data": True,
            "factor_profit_rate": {"price_channel": 0.7, "ma_cross": 0.5},
            # 只有 ma_cross 有参数推荐，price_channel 缺失
            "parameter_clusters": {"ma_cross": {"fast": [5, 7, 10], "slow": [20, 30, 40]}},
        }
        seeds = suggestion_to_seed_genes(suggestion)
        by_name = {g["name"]: g for g in seeds}
        # price_channel 必须存在且 params 非空（PARAM_SPACE 兜底：period 中位数=20）
        self.assertIn("price_channel", by_name)
        pc_params = by_name["price_channel"]["params"]
        self.assertTrue(pc_params, "price_channel 种子基因 params 不应为空")
        self.assertEqual(pc_params.get("period"), 20)
        # ma_cross 仍走 parameter_clusters 中位数，不受影响
        self.assertEqual(by_name["ma_cross"]["params"]["fast"], 7)
        self.assertEqual(by_name["ma_cross"]["params"]["slow"], 30)
        # 所有种子基因 params 均非空
        for g in seeds:
            self.assertTrue(g["params"], f"{g['name']} params 不应为空")


# ---------------------------------------------------------------------------
# 测试 2：manual_backtest_to_seed / grid_search_best_to_seed
# ---------------------------------------------------------------------------
class TestManualBacktestToSeed(unittest.TestCase):
    """手动回测 → 种子基因转换。"""

    def test_not_profitable_returns_none(self):
        """盈利阈值未达 → None（不是异常）。"""
        metrics = {"sharpe": -0.1, "total_return": -0.05, "max_drawdown": 0.03}
        self.assertIsNone(
            manual_backtest_to_seed("rb", "gene", {"gene": {}}, metrics)
        )

    def test_non_gene_strategy_skipped(self):
        """非 gene 策略即使盈利也跳过（避免信息损失）。"""
        metrics = {"sharpe": 1.5, "total_return": 0.2, "max_drawdown": 0.05}
        self.assertIsNone(
            manual_backtest_to_seed("rb", "ma_cross", {"fast": 5}, metrics)
        )

    def test_gene_strategy_profitable_returns_gene(self):
        """gene 策略 + 盈利 → 返回基因（深拷贝）。"""
        gene = {
            "type": "factor", "name": "ma_cross",
            "params": {"fast": 5, "slow": 20},
            "stop_mult": 2.5, "tp_mult": 0.0,
            "allow_long": True, "allow_short": True, "lots": 1,
        }
        # 必须满足 PROFIT_RULES 全部阈值：
        # total_return > 0.02, sharpe >= 0.3, max_drawdown <= 0.35,
        # win_rate >= 0.35, num_closing_trades >= 6
        metrics = {
            "sharpe": 1.5, "total_return": 0.2,
            "max_drawdown": 0.05, "win_rate": 0.55,
            "num_closing_trades": 20,
        }
        result = manual_backtest_to_seed("rb", "gene", {"gene": gene}, metrics)
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "ma_cross")
        # 返回的是拷贝，原字典不受影响
        self.assertIsNot(result, gene)

    def test_empty_gene_param_returns_none(self):
        """gene 策略但 params 里没 gene key → None。"""
        metrics = {"sharpe": 1.5, "total_return": 0.2, "max_drawdown": 0.05}
        self.assertIsNone(
            manual_backtest_to_seed("rb", "gene", {"something": 1}, metrics)
        )

    def test_grid_search_equivalent(self):
        """grid_search_best_to_seed 与 manual_backtest_to_seed 同逻辑。"""
        gene = {"type": "factor", "name": "rsi_reversal",
                "params": {"period": 14, "oversold": 30},
                "stop_mult": 2.5, "tp_mult": 0.0,
                "allow_long": True, "allow_short": True, "lots": 1}
        metrics = {
            "sharpe": 2.0, "total_return": 0.3,
            "max_drawdown": 0.04, "win_rate": 0.60,
            "num_closing_trades": 15,
        }
        seed1 = manual_backtest_to_seed("rb", "gene", {"gene": gene}, metrics)
        seed2 = grid_search_best_to_seed("rb", "gene", {"gene": gene}, metrics)
        self.assertEqual(gene_signature(seed1), gene_signature(seed2))


# ---------------------------------------------------------------------------
# 测试 3：EvolutionBooster 门面
# ---------------------------------------------------------------------------
class TestEvolutionBooster(unittest.TestCase):
    """EvolutionBooster 门面的三条路径接口。"""

    def setUp(self):
        self.booster = EvolutionBooster()

    # ---------- feed_feedback_loop ----------
    def test_feed_fb_normal(self):
        """正常 analyze → 返回种子列表。"""
        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": True,
            "sample_count": 50,
            "summary": "样本充足，建议关注 ma_cross",
            "factor_profit_rate": {"ma_cross": 0.6, "rsi_reversal": 0.4},
            "parameter_clusters": {
                "ma_cross": {"fast": [5, 7], "slow": [20, 30]},
            },
        }
        self.booster._feedback_loop = fb_mock
        result = self.booster.feed_feedback_loop("rb")
        self.assertTrue(result["has_enough_data"])
        self.assertGreaterEqual(len(result["seeds"]), 1)
        self.assertEqual(result["sample_count"], 50)
        self.assertIn("ma_cross", result["source_summary"])

    def test_feed_fb_analyze_exception(self):
        """analyze 抛异常 → 空种子 + source_summary 含错误信息。"""
        fb_mock = MagicMock()
        fb_mock.analyze.side_effect = RuntimeError("数据库断连")
        self.booster._feedback_loop = fb_mock
        result = self.booster.feed_feedback_loop("rb")
        self.assertEqual(result["seeds"], [])
        self.assertFalse(result["has_enough_data"])
        self.assertIn("分析失败", result["source_summary"])

    def test_feed_fb_unavailable(self):
        """feedback_loop 为 None → 兜底返回。"""
        self.booster._feedback_loop = None
        # 强制让 lazy property 返回 None
        with patch.object(EvolutionBooster, "feedback_loop", new_callable=lambda: property(lambda self: None)):
            result = self.booster.feed_feedback_loop("rb")
        self.assertEqual(result["seeds"], [])
        self.assertIn("不可用", result["source_summary"])

    # ---------- feed_manual_backtest / feed_grid_search ----------
    def test_feed_manual_not_profitable(self):
        """未盈利 → 返回 None（不抛异常）。"""
        metrics = {
            "sharpe": -0.5, "total_return": -0.1,
            "max_drawdown": 0.03, "win_rate": 0.30,
            "num_closing_trades": 5,
        }
        self.assertIsNone(
            self.booster.feed_manual_backtest("rb", "gene", {"gene": {}}, metrics)
        )

    def test_feed_manual_profitable_gene(self):
        """盈利 gene 策略 → 返回种子基因。"""
        gene = {"type": "factor", "name": "ma_cross",
                "params": {"fast": 5, "slow": 20},
                "stop_mult": 2.5, "tp_mult": 0.0,
                "allow_long": True, "allow_short": True, "lots": 1}
        metrics = {
            "sharpe": 1.5, "total_return": 0.2,
            "max_drawdown": 0.05, "win_rate": 0.55,
            "num_closing_trades": 20,
        }
        seed = self.booster.feed_manual_backtest("rb", "gene", {"gene": gene}, metrics)
        self.assertIsNotNone(seed)
        self.assertEqual(seed["name"], "ma_cross")

    # ---------- collect_all_boost_seeds ----------
    def test_collect_deduplicates(self):
        """FeedbackLoop 种子和盈利库种子签名去重。"""
        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": True,
            "sample_count": 50,
            "summary": "ok",
            "factor_profit_rate": {"ma_cross": 0.6},
            "parameter_clusters": {
                "ma_cross": {"fast": [5], "slow": [20]},
            },
        }
        self.booster._feedback_loop = fb_mock

        gene_a = {"type": "factor", "name": "ma_cross",
                  "params": {"fast": 5, "slow": 20},
                  "stop_mult": 2.5, "tp_mult": 0.0,
                  "allow_long": True, "allow_short": True, "lots": 1}
        # load_profitable 返回与 FB 同样的基因
        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            return_value=[{"symbol": "rb", "gene": gene_a, "fitness": 1.0}],
        ):
            seeds = self.booster.collect_all_boost_seeds("rb")

        sigs = [gene_signature(s) for s in seeds]
        self.assertEqual(len(sigs), len(set(sigs)), "种子签名应全部唯一")

    def test_collect_symbol_filter(self):
        """load_profitable 里其他品种的基因应被过滤。"""
        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": False,
            "summary": "样本不足",
            "factor_profit_rate": {},
            "parameter_clusters": {},
        }
        self.booster._feedback_loop = fb_mock
        # load_profitable 返回两个品种
        gene_other = {"type": "factor", "name": "rsi_reversal",
                       "params": {"period": 14, "oversold": 30},
                       "stop_mult": 2.5, "tp_mult": 0.0,
                       "allow_long": True, "allow_short": True, "lots": 1}
        gene_rb = {"type": "factor", "name": "ma_cross",
                    "params": {"fast": 5, "slow": 20},
                    "stop_mult": 2.5, "tp_mult": 0.0,
                    "allow_long": True, "allow_short": True, "lots": 1}
        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            return_value=[
                {"symbol": "cu", "gene": gene_other, "fitness": 0.8},
                {"symbol": "rb", "gene": gene_rb, "fitness": 1.0},
            ],
        ):
            seeds = self.booster.collect_all_boost_seeds("rb")
        names = [s["name"] for s in seeds]
        self.assertIn("ma_cross", names)
        self.assertNotIn("rsi_reversal", names)


# ---------------------------------------------------------------------------
# 测试 4：run_enhanced_evolve（含 finally 恢复 + 异常兜底）
# ---------------------------------------------------------------------------
class TestRunEnhancedEvolve(unittest.TestCase):
    """run_enhanced_evolve 确保不破坏原 orchestrator + 异常有默认值。"""

    def test_injects_seeds_and_restores(self):
        """boost 种子注入后 finally 恢复原 load_seed_pool。"""
        orch_mock = MagicMock()
        original_load = MagicMock(return_value=[{"type": "factor", "name": "x", "params": {}}])
        orch_mock.load_seed_pool = original_load
        orch_mock.run.return_value = {"top_gene": {"name": "best"}, "generations": 10}

        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": True,
            "summary": "ok",
            "factor_profit_rate": {"ma_cross": 0.6},
            "parameter_clusters": {
                "ma_cross": {"fast": [5], "slow": [20]},
            },
        }

        booster = EvolutionBooster(orchestrator=orch_mock)
        booster._feedback_loop = fb_mock

        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            return_value=[],
        ):
            result = booster.run_enhanced_evolve(
                "rb", "2020-01-01", "2024-01-01", "D",
                generations=5, pop_size=6,
            )

        # 验证 run 被调且 boost_meta 存在
        self.assertIn("boost_meta", result)
        self.assertEqual(result["boost_meta"]["boost_seed_count"], 1)
        # finally 恢复了原方法
        self.assertIs(orch_mock.load_seed_pool, original_load)

    def test_orchestrator_none_returns_error(self):
        """orchestrator=None → 返回 error 字典，不抛异常。"""
        booster = EvolutionBooster(orchestrator=None)
        result = booster.run_enhanced_evolve(
            "rb", "2020-01-01", "2024-01-01", "D",
        )
        self.assertIn("error", result)

    def test_run_exception_has_default(self):
        """orch.run 抛异常 → result 含 error 默认值 + finally 恢复。"""
        orch_mock = MagicMock()
        original_load = MagicMock(return_value=[])
        orch_mock.load_seed_pool = original_load
        orch_mock.run.side_effect = RuntimeError("回测服务挂了")

        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": False,
            "summary": "样本不足",
            "factor_profit_rate": {},
            "parameter_clusters": {},
        }

        booster = EvolutionBooster(orchestrator=orch_mock)
        booster._feedback_loop = fb_mock

        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            return_value=[],
        ):
            result = booster.run_enhanced_evolve(
                "rb", "2020-01-01", "2024-01-01", "D",
            )

        self.assertIn("error", result)
        self.assertIn("boost_meta", result)
        # 关键：finally 恢复了原方法
        self.assertIs(orch_mock.load_seed_pool, original_load)


# ---------------------------------------------------------------------------
# 测试 5：suggest_dashboard
# ---------------------------------------------------------------------------
class TestSuggestDashboard(unittest.TestCase):
    """suggest_dashboard 返回给 GUI 的面板数据。"""

    def test_normal(self):
        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": True,
            "sample_count": 50,
            "summary": "ok",
            "factor_profit_rate": {"ma_cross": 0.6, "rsi_reversal": 0.4},
            "parameter_clusters": {
                "ma_cross": {"fast": [5, 7], "slow": [20, 30]},
            },
            "suggested_seed_size": 15,
        }
        booster = EvolutionBooster()
        booster._feedback_loop = fb_mock

        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            return_value=[
                {"symbol": "rb", "gene": {}, "fitness": 1.0},
                {"symbol": "rb", "gene": {}, "fitness": 0.9},
            ],
        ):
            dash = booster.suggest_dashboard("rb")

        self.assertEqual(dash["symbol"], "rb")
        self.assertTrue(dash["has_enough_data"])
        self.assertEqual(len(dash["top_factors"]), 2)
        self.assertEqual(dash["suggested_seed_size"], 15)
        self.assertEqual(dash["profitable_store_count"], 2)

    def test_profitable_store_exception(self):
        """load_profitable 抛异常 → profitable_store_count=0。"""
        fb_mock = MagicMock()
        fb_mock.analyze.return_value = {
            "has_enough_data": False,
            "summary": "样本不足",
            "factor_profit_rate": {},
            "parameter_clusters": {},
        }
        booster = EvolutionBooster()
        booster._feedback_loop = fb_mock

        with patch(
            "futures_quant.app.evolution_boost.load_profitable",
            side_effect=OSError("文件损坏"),
        ):
            dash = booster.suggest_dashboard("rb")
        self.assertEqual(dash["profitable_store_count"], 0)


# ---------------------------------------------------------------------------
# 测试 6：get_evolution_booster 便捷工厂
# ---------------------------------------------------------------------------
class TestGetEvolutionBoosterFactory(unittest.TestCase):
    """便捷工厂返回可用实例。"""

    def test_factory_returns_instance(self):
        booster = get_evolution_booster()
        self.assertIsInstance(booster, EvolutionBooster)
        # 核心方法可调用
        self.assertIsInstance(
            booster.suggest_dashboard("rb"), dict
        )


# ---------------------------------------------------------------------------
# 测试 7：_walk_forward_validate（M8-01 防过拟合分段验证）
# ---------------------------------------------------------------------------
class TestWalkForwardValidate(unittest.TestCase):
    """Walk-Forward 分段验证：各分支 + 防未来函数语义。"""

    def _make_booster(self, eval_results):
        """构造 orchestrator mock，_evaluate_gene 返回预设结果序列。"""
        orch_mock = MagicMock()
        orch_mock._evaluate_gene.side_effect = eval_results
        orch_mock._evaluation_failed.return_value = {
            "metrics": {}, "fitness": -100.0, "profitable": False,
            "reasons": ["fail"], "run_id": None, "data_fingerprint": None,
            "trades": [], "equity_curve": [], "duration_ms": None,
        }
        return EvolutionBooster(orchestrator=orch_mock)

    def _profitable_eval(self, sharpe=1.0, ret=0.1):
        """构造一个通过 PROFIT_RULES 的评估结果。"""
        return {
            "metrics": {
                "sharpe": sharpe, "total_return": ret,
                "max_drawdown": 0.05, "win_rate": 0.6,
                "num_closing_trades": 10,
            },
            "profitable": True, "reasons": [], "fitness": 1.0,
        }

    def test_short_interval_returns_error(self):
        """区间过短（< folds*30 天）→ 返回 error，不执行回测。"""
        booster = self._make_booster([])
        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "2024-01-01", "2024-02-01", "D", folds=3,
        )
        self.assertIn("error", wf)
        self.assertEqual(wf["windows"], [])
        # _evaluate_gene 不应被调用
        booster.orchestrator._evaluate_gene.assert_not_called()

    def test_invalid_dates_returns_error(self):
        """非法日期 → 返回 error。"""
        booster = self._make_booster([])
        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "not-a-date", "2024-02-01", "D", folds=3,
        )
        self.assertIn("error", wf)

    def test_normal_windows_compute_stats(self):
        """3 折验证：2 折达标 1 折未达标 → win_rate≈0.667。"""
        booster = self._make_booster([
            self._profitable_eval(sharpe=1.5, ret=0.12),
            self._profitable_eval(sharpe=0.8, ret=0.05),
            {"metrics": {"sharpe": -0.2, "total_return": -0.01,
                         "max_drawdown": 0.4, "win_rate": 0.2,
                         "num_closing_trades": 3},
             "profitable": False, "reasons": ["未达标"], "fitness": -0.5},
        ])
        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "2020-01-01", "2024-01-01", "D", folds=3,
        )
        self.assertEqual(wf["completed"], 3)
        self.assertAlmostEqual(wf["win_rate"], 2 / 3, places=2)
        self.assertAlmostEqual(wf["avg_sharpe"], (1.5 + 0.8 - 0.2) / 3, places=2)
        self.assertEqual(len(wf["windows"]), 3)
        # 每个窗口应含训练/验证区间，训练段结束不晚于验证段起点（不重叠）
        for w in wf["windows"]:
            self.assertLessEqual(w["train_end"], w["val_start"])

    def test_abort_stops_early(self):
        """should_abort 在第二折返回 True → 提前停止。"""
        booster = self._make_booster([
            self._profitable_eval(sharpe=1.0),
            self._profitable_eval(sharpe=1.0),
        ])
        calls = {"n": 0}

        def _abort():
            calls["n"] += 1
            return calls["n"] >= 2

        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "2020-01-01", "2024-01-01", "D", folds=3,
            should_abort=_abort,
        )
        # 第二折开始前中断 → 只完成 1 折
        self.assertLessEqual(wf["completed"], 2)

    def test_evaluate_exception_falls_back(self):
        """验证段回测抛异常 → _evaluation_failed 兜底，不中断整体。"""
        orch_mock = MagicMock()
        orch_mock._evaluate_gene.side_effect = RuntimeError("回测崩溃")
        orch_mock._evaluation_failed.return_value = {
            "metrics": {}, "fitness": -100.0, "profitable": False,
            "reasons": ["fail"], "run_id": None, "data_fingerprint": None,
            "trades": [], "equity_curve": [], "duration_ms": None,
        }
        booster = EvolutionBooster(orchestrator=orch_mock)
        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "2020-01-01", "2024-01-01", "D", folds=3,
        )
        self.assertEqual(wf["completed"], 3)
        self.assertEqual(wf["win_rate"], 0.0)

    def test_validate_start_shifted_by_warmup(self):
        """M7.5：验证段回测的 start 应前移 warmup 天（预热取验证段之前的历史），
        避免验证段（约 1/3 窗口）减去 warmup=60 根后有效交易根为负、永远无信号。
        断言 _evaluate_gene 收到的 start 早于验证段起点，且 warmup 参数透传。"""
        booster = self._make_booster([self._profitable_eval(sharpe=1.0)])
        wf = booster._walk_forward_validate(
            {"type": "factor", "name": "ma_cross", "params": {}},
            "rb", "2020-01-01", "2024-01-01", "D", folds=3, warmup=60,
        )
        self.assertEqual(wf["completed"], 3)
        # 第一折：seg_end = 2020-01-01 + 487 天 ≈ 2021-05-02；val_start = seg_end - 162 天 ≈ 2020-11-21
        # bt_start = val_start - 60 天，应早于 val_start（预热取自验证段之前）
        args, kwargs = booster.orchestrator._evaluate_gene.call_args
        # 位置签名：_evaluate_gene(gene, symbol, start, end, period, warmup=..., ...)
        # call_args 是最后一次调用（折3），比对折3的验证段区间
        bt_start, bt_end = args[2], args[3]
        last_window = wf["windows"][-1]
        self.assertLess(bt_start, last_window["val_start"], "bt_start 应早于验证段起点")
        self.assertEqual(bt_end, last_window["val_end"])
        self.assertEqual(kwargs.get("warmup"), 60)


# ---------------------------------------------------------------------------
# 测试 8：walk_forward_dashboard（M8-01 GUI 接入，独立方法）
# ---------------------------------------------------------------------------
class TestWalkForwardDashboard(unittest.TestCase):
    """EvolutionBooster.walk_forward_dashboard：GUI 面板数据入口。"""

    def _booster_with_feedback(self, analyze_result=None):
        """构造带 mock FeedbackLoop 的 booster，返回建议。

        analyze_result 为 None 时用默认「样本充足」建议；显式传 dict
        （含空 dict）则原样返回，便于测「无建议」分支。
        """
        fb_mock = MagicMock()
        if analyze_result is None:
            analyze_result = {
                "has_enough_data": True,
                "sample_count": 60,
                "summary": "ok",
                "factor_profit_rate": {"ma_cross": 0.7, "rsi_reversal": 0.3},
                "parameter_clusters": {
                    "ma_cross": {"fast": [5, 7], "slow": [20, 30]},
                },
                "suggested_seed_size": 15,
            }
        fb_mock.analyze.return_value = analyze_result
        booster = EvolutionBooster()
        booster._feedback_loop = fb_mock
        return booster, fb_mock

    def test_normal_delegates_to_validate(self):
        """正常：复用 Top-1 建议种子并转发 _walk_forward_validate。"""
        booster, _ = self._booster_with_feedback()
        # mock 底层验证，避免真实回测；断言转发参数正确
        with patch.object(
            booster, "_walk_forward_validate",
            return_value={"completed": 3, "win_rate": 0.67,
                          "avg_sharpe": 0.5, "avg_return": 0.03,
                          "windows": [{"profitable": True, "metrics": {}}]},
        ) as m_validate:
            wf = booster.walk_forward_dashboard(
                "rb", "2020-01-01", "2024-01-01", "D", folds=3,
            )
        self.assertEqual(wf["completed"], 3)
        # 转发到 _walk_forward_validate：gene 为非空 dict，区间/周期/folds 正确
        self.assertEqual(m_validate.call_count, 1)
        args, kwargs = m_validate.call_args
        self.assertEqual(args[1], "rb")
        self.assertEqual(args[2], "2020-01-01")
        self.assertEqual(args[3], "2024-01-01")
        self.assertEqual(args[4], "D")
        self.assertEqual(kwargs.get("folds"), 3)
        self.assertIsInstance(args[0], dict)
        self.assertTrue(args[0])  # gene 非空

    def test_no_seed_returns_error(self):
        """无足够反馈（analyze 空建议）→ 返回 error，不调用验证。"""
        booster, _ = self._booster_with_feedback({})
        with patch.object(booster, "_walk_forward_validate") as m_validate:
            wf = booster.walk_forward_dashboard(
                "rb", "2020-01-01", "2024-01-01", "D",
            )
        self.assertIn("error", wf)
        self.assertEqual(wf["windows"], [])
        m_validate.assert_not_called()

    def test_analyze_exception_returns_error(self):
        """feedback_loop.analyze 抛异常 → 返回 error 兜底。"""
        booster, fb_mock = self._booster_with_feedback()
        fb_mock.analyze.side_effect = RuntimeError("feedback 崩溃")
        with patch.object(booster, "_walk_forward_validate") as m_validate:
            wf = booster.walk_forward_dashboard(
                "rb", "2020-01-01", "2024-01-01", "D",
            )
        self.assertIn("error", wf)
        m_validate.assert_not_called()

    def test_validate_exception_returns_error(self):
        """_walk_forward_validate 抛异常 → 非阻塞 error 兜底。"""
        booster, _ = self._booster_with_feedback()
        with patch.object(
            booster, "_walk_forward_validate", side_effect=RuntimeError("验证失败"),
        ):
            wf = booster.walk_forward_dashboard(
                "rb", "2020-01-01", "2024-01-01", "D",
            )
        self.assertIn("error", wf)
        self.assertEqual(wf["windows"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
