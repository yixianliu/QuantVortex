# -*- coding: utf-8 -*-
"""futures_quant.app.feedback_loop.FeedbackLoop 单元测试。

验证点：
- analyze 小样本返回空建议（has_enough_data=False）
- _extract_leaf_factors：树形基因（嵌套 op/factor）与扁平基因、空基因
- _is_profitable_sample：阈值边界（sharpe、total_return、max_drawdown）
- parameter_clusters：盈利档位显著高于非盈利档位时给出推荐
- collect_symbol_history：从 backtest_runs / evolution_history / 盈利库三方聚合
- get_feedback_loop：单例返回
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from futures_quant.app.feedback_loop import FeedbackLoop, get_feedback_loop


class TestExtractLeafFactors(unittest.TestCase):
    """_extract_leaf_factors：递归提取叶子因子名与参数。"""

    def test_tree_gene(self):
        gene = {
            "type": "op",
            "name": "and",
            "left": {
                "type": "factor",
                "name": "ma_cross",
                "params": {"fast": 5, "slow": 20},
            },
            "right": {
                "type": "factor",
                "name": "rsi",
                "params": {"period": 14},
            },
        }
        factors, params = FeedbackLoop._extract_leaf_factors(gene)
        self.assertEqual(sorted(factors), ["ma_cross", "rsi"])
        self.assertEqual(params["ma_cross"], {"fast": 5, "slow": 20})
        self.assertEqual(params["rsi"], {"period": 14})

    def test_flat_gene(self):
        gene = {"type": "factor", "name": "ma_cross", "params": {"fast": 5}}
        factors, params = FeedbackLoop._extract_leaf_factors(gene)
        self.assertEqual(factors, ["ma_cross"])
        self.assertEqual(params["ma_cross"], {"fast": 5})

    def test_legacy_flat_gene(self):
        gene = {"entry": "boll", "params": {"period": 20}}
        factors, params = FeedbackLoop._extract_leaf_factors(gene)
        self.assertEqual(factors, ["boll"])
        self.assertEqual(params["boll"], {"period": 20})

    def test_empty_gene(self):
        self.assertEqual(FeedbackLoop._extract_leaf_factors(None), ([], {}))
        self.assertEqual(FeedbackLoop._extract_leaf_factors({}), ([], {}))
        self.assertEqual(FeedbackLoop._extract_leaf_factors({"type": "unknown"}), ([], {}))


class TestIsProfitableSample(unittest.TestCase):
    """_is_profitable_sample：盈利判定阈值边界。"""

    def test_all_pass(self):
        self.assertTrue(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 1.5,
                "total_return": 0.10,
                "max_drawdown": 0.20,
                "num_closing_trades": 20,
            })
        )

    def test_sharpe_below(self):
        self.assertFalse(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 0.29,
                "total_return": 0.10,
                "max_drawdown": 0.20,
            })
        )

    def test_sharpe_exactly_threshold(self):
        # sharpe == 0.3 应该通过（>=）
        self.assertTrue(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 0.3,
                "total_return": 0.05,
                "max_drawdown": 0.20,
            })
        )

    def test_total_return_at_threshold(self):
        # total_return == 0.02 不通过（<=，需 > 0.02）
        self.assertFalse(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 1.0,
                "total_return": 0.02,
                "max_drawdown": 0.20,
            })
        )

    def test_total_return_above_threshold(self):
        self.assertTrue(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 1.0,
                "total_return": 0.021,
                "max_drawdown": 0.20,
            })
        )

    def test_max_drawdown_above(self):
        self.assertFalse(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 1.0,
                "total_return": 0.10,
                "max_drawdown": 0.36,
            })
        )

    def test_max_drawdown_at_threshold(self):
        # max_drawdown == 0.35 通过（<= 0.35）
        self.assertTrue(
            FeedbackLoop._is_profitable_sample({
                "sharpe": 1.0,
                "total_return": 0.10,
                "max_drawdown": 0.35,
            })
        )

    def test_empty_metrics(self):
        self.assertFalse(FeedbackLoop._is_profitable_sample({}))
        self.assertFalse(FeedbackLoop._is_profitable_sample(None))


class TestAnalyzeInsufficientSamples(unittest.TestCase):
    """analyze：样本不足时返回空建议。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb_loop_test_")
        self.loop = FeedbackLoop()

    @patch.object(FeedbackLoop, "collect_symbol_history")
    def test_insufficient_samples(self, mock_collect):
        mock_collect.return_value = {
            "backtest_runs": [],
            "evolution_history": [],
            "profitable_store": [],
            "total_count": 3,
        }
        result = self.loop.analyze("rb", min_samples=10)
        self.assertFalse(result["has_enough_data"])
        self.assertEqual(result["sample_count"], 0)
        self.assertIn("样本不足", result["summary"])
        self.assertEqual(result["factor_frequency"], {})
        self.assertEqual(result["parameter_clusters"], {})
        # 0 个盈利样本 → max(6, min(24, 0)) = 6
        self.assertEqual(result["suggested_seed_size"], 6)
        self.assertEqual(result["symbol"], "rb")
        self.assertIsInstance(result["timestamp"], str)


class TestAnalyzeWithSamples(unittest.TestCase):
    """analyze：有足够样本时的聚类与推荐逻辑。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb_loop_test_")
        self.loop = FeedbackLoop()

    def _evo_row(self, gene, metrics):
        return {"gene": gene, "metrics": metrics, "source": "evolve_history"}

    def _prof_row(self, gene, metrics):
        return {"gene": gene, "metrics": metrics, "source": "profitable_store"}

    def test_enough_samples_profitable(self):
        ma_gene = {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}}
        rsi_gene = {"type": "factor", "name": "rsi", "params": {"period": 14}}

        # 8 个盈利样本全部带 ma_cross(fast=5)；4 个非盈利样本带 rsi
        evolution = []
        for _ in range(8):
            evolution.append(self._evo_row(
                ma_gene,
                {"sharpe": 1.0, "total_return": 0.10, "max_drawdown": 0.20},
            ))
        for _ in range(4):
            evolution.append(self._evo_row(
                rsi_gene,
                {"sharpe": 0.1, "total_return": -0.05, "max_drawdown": 0.50},
            ))

        collected = {
            "backtest_runs": [],
            "evolution_history": evolution,
            "profitable_store": [],
            "total_count": 12,
        }

        with patch.object(FeedbackLoop, "collect_symbol_history", return_value=collected):
            result = self.loop.analyze("rb", min_samples=10)

        self.assertTrue(result["has_enough_data"])
        self.assertEqual(result["sample_count"], 12)
        self.assertEqual(result["factor_frequency"]["ma_cross"], 8)
        self.assertEqual(result["factor_frequency"]["rsi"], 4)
        # ma_cross 盈利率 100%，rsi 盈利率 0%
        self.assertEqual(result["factor_profit_rate"]["ma_cross"], 1.0)
        self.assertEqual(result["factor_profit_rate"]["rsi"], 0.0)
        # ma_cross fast=5 在盈利中出现 8 次、非盈利 0 次 → 应进入推荐
        clusters = result["parameter_clusters"]
        self.assertIn("ma_cross", clusters)
        self.assertIn("fast", clusters["ma_cross"])
        self.assertIn(5, clusters["ma_cross"]["fast"])
        # 建议种子池：盈利样本 8 × 3 = 24，上限 24
        self.assertEqual(result["suggested_seed_size"], 24)
        self.assertIn("反馈闭环", result["summary"])


class TestCollectSymbolHistory(unittest.TestCase):
    """collect_symbol_history：三方数据聚合。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fb_loop_test_")
        self.loop = FeedbackLoop()

    def test_aggregates_three_sources(self):
        bt_store = self.loop.bt_store
        ev_store = self.loop.ev_store

        bt_store.recent_runs = MagicMock(return_value=[
            {
                "run_id": "run1",
                "params_json": json.dumps({"strategy": {"name": "ma", "params": {"fast": 5}}}),
                "strategy_name": "ma",
                "metrics_json": json.dumps({"sharpe": 1.0}),
                "created_at": "2026-01-01",
            }
        ])
        bt_store.recent_history = MagicMock(return_value=[
            {
                "symbol": "rb",
                "gene_json": json.dumps({"type": "factor", "name": "rsi", "params": {"period": 14}}),
                "metrics_json": json.dumps({"sharpe": 0.5}),
                "ts": "2026-01-02",
                "id": 1,
            }
        ])

        with patch(
            "futures_quant.app.feedback_loop.load_profitable",
            return_value=[
                {"symbol": "rb", "gene": {"type": "factor", "name": "boll", "params": {"period": 20}},
                 "metrics": {"sharpe": 1.2}},
            ],
        ):
            collected = self.loop.collect_symbol_history("rb", limit=50)

        self.assertEqual(collected["total_count"], 3)
        self.assertEqual(len(collected["backtest_runs"]), 1)
        self.assertEqual(len(collected["evolution_history"]), 1)
        self.assertEqual(len(collected["profitable_store"]), 1)
        self.assertEqual(collected["backtest_runs"][0]["source"], "backtest_run")
        self.assertEqual(collected["evolution_history"][0]["source"], "evolve_history")
        # profitable_store 条目直接来自 load_profitable，不附加 source 字段
        self.assertEqual(collected["profitable_store"][0]["symbol"], "rb")
        self.assertEqual(collected["profitable_store"][0]["gene"]["name"], "boll")


class TestGetFeedbackLoop(unittest.TestCase):
    """get_feedback_loop：便捷工厂返回 FeedbackLoop 实例。"""

    def test_returns_instance(self):
        loop = get_feedback_loop()
        self.assertIsInstance(loop, FeedbackLoop)
        self.assertIsNotNone(loop.bt_store)
        self.assertIsNotNone(loop.ev_store)


if __name__ == "__main__":
    unittest.main()
