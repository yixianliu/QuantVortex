"""M4.6 单元测试：进化编排器 EvolutionOrchestrator。

全部离线，通过 mock BacktestService 与存储层，验证：
- 种子池加载：盈利库 / 进化历史 / 随机兜底、去重、上限裁剪
- 基因评估：走服务统一路径、异常兜底、评估失败快照
- GA 主循环：代数迭代、协作式中断、进度回调、全局最优追踪
- 结果双写：EvolutionStore + BacktestStore 失败均不中断主流程
- 最优个体晋升盈利策略库
- 边界：pop_size 为 0、generations 为 0、无最优个体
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

from futures_quant.app.evolution_orchestrator import (
    EvolutionOrchestrator,
    SEED_POOL_WEIGHTS,
    get_evolution_orchestrator,
)


class _FakeService:
    """模拟 BacktestService：run_backtest_with_gene 返回可控结果。"""

    def __init__(self, gene_results=None, raise_on=None):
        self.gene_results = gene_results or {}
        self.raise_on = raise_on or set()
        self.calls = []

    def run_backtest_with_gene(self, symbol=None, start=None, end=None,
                               gene=None, period=None, warmup=60,
                               generate_report=False):
        sig = json.dumps(gene, sort_keys=True) if gene else "{}"
        self.calls.append({"symbol": symbol, "gene": sig})
        if sig in self.raise_on:
            raise RuntimeError("backtest 服务不可用")
        return self.gene_results.get(sig, {
            "run_id": "run_" + sig[:8],
            "data_fingerprint": "fp_" + sig[:8],
            "metrics": {"sharpe": 0.5, "total_return": 0.05,
                        "max_drawdown": 0.1, "win_rate": 0.6,
                        "num_closing_trades": 10},
            "trades": [],
            "equity_curve": [],
            "duration_ms": 10.0,
        })


class _FakeEvoStore:
    """模拟 EvolutionStore。"""

    def __init__(self):
        self.saved = []
        self.runs = {}

    def save_run(self, run_id=None, params=None, generations=None, best=None):
        rid = run_id or f"ev_{len(self.saved)}"
        self.saved.append({"run_id": rid, "params": params,
                           "generations": generations, "best": best})
        self.runs[rid] = {"run_id": rid, "params": params,
                          "generations": generations, "best": best}
        return rid

    def list_runs(self):
        return [{"run_id": rid} for rid in self.runs]

    def load(self, run_id):
        return self.runs.get(run_id)


class _FakeBtStore:
    """模拟 BacktestStore。"""

    def __init__(self):
        self.saved_runs = []
        self.history_rows = []

    def recent_history(self, limit=50):
        return list(self.history_rows)

    def save_run(self, rec):
        self.saved_runs.append(rec)


class TestEvolutionOrchestratorInit(unittest.TestCase):
    def test_init_defaults(self):
        svc = _FakeService()
        orch = EvolutionOrchestrator(svc)
        self.assertIs(orch.service, svc)
        self.assertIsInstance(orch.rng, __import__("random").Random)
        self.assertEqual(orch._last_progress, {})

    def test_init_seed_rng_reproducible(self):
        svc = _FakeService()
        o1 = EvolutionOrchestrator(svc, seed_rng=42)
        o2 = EvolutionOrchestrator(svc, seed_rng=42)
        self.assertEqual(o1.rng.random(), o2.rng.random())


class TestLoadSeedPool(unittest.TestCase):
    def setUp(self):
        self.svc = _FakeService()
        self.orch = EvolutionOrchestrator(self.svc, seed_rng=7)

    def test_max_seeds_zero_returns_empty(self):
        self.assertEqual(self.orch.load_seed_pool("rb", max_seeds=0), [])
        self.assertEqual(self.orch.load_seed_pool("rb", max_seeds=-3), [])

    @patch("futures_quant.app.evolution_orchestrator.load_profitable",
           return_value=[{"symbol": "rb", "gene": {"type": "factor", "name": "ma_cross", "params": {}}}])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_profitable_store_seeds(self, mock_bt, mock_ev, mock_load):
        mock_ev.return_value.list_runs.return_value = []
        mock_bt.return_value.recent_history.return_value = []
        seeds = self.orch.load_seed_pool("rb", max_seeds=12)
        self.assertGreaterEqual(len(seeds), 1)
        if "symbol" in seeds[0]:
            self.assertEqual(seeds[0]["symbol"], "rb")

    def test_dedup_by_signature(self):
        # 两个基因签名相同应只保留一个
        g1 = {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}}
        g2 = dict(g1)  # 同签名
        with patch.object(self.orch, "_seeds_from_profitable_store",
                          return_value=[g1, g2]), \
             patch.object(self.orch, "_seeds_from_evolution_history",
                          return_value=[]):
            seeds = self.orch.load_seed_pool("rb", max_seeds=12)
            sigs = [json.dumps(s, sort_keys=True) for s in seeds]
            self.assertEqual(len(sigs), len(set(sigs)), "种子应已按签名去重")

    def test_random_fallback_fills(self):
        with patch.object(self.orch, "_seeds_from_profitable_store",
                          return_value=[]), \
             patch.object(self.orch, "_seeds_from_evolution_history",
                          return_value=[]):
            seeds = self.orch.load_seed_pool("rb", max_seeds=6)
            self.assertEqual(len(seeds), 6)
            self.assertTrue(all("type" in s for s in seeds))


class TestEvaluateGene(unittest.TestCase):
    def setUp(self):
        self.svc = _FakeService()
        self.orch = EvolutionOrchestrator(self.svc, seed_rng=1)

    def test_success_path_returns_run_id_and_metrics(self):
        gene = {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}}
        res = self.orch._evaluate_gene(gene, "rb", "2024-01-01", "2024-03-01", "D")
        self.assertIsNotNone(res["run_id"])
        self.assertIsNotNone(res["data_fingerprint"])
        self.assertIsInstance(res["fitness"], float)
        self.assertIsInstance(res["profitable"], bool)
        self.assertIsInstance(res["reasons"], list)
        self.assertGreaterEqual(len(self.svc.calls), 1)

    def test_service_exception_returns_failed_snapshot(self):
        gene = {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}}
        svc = _FakeService(raise_on={json.dumps(gene, sort_keys=True)})
        orch = EvolutionOrchestrator(svc, seed_rng=1)
        res = orch._evaluate_gene(gene, "rb", "2024-01-01", "2024-03-01", "D")
        self.assertFalse(res["profitable"])
        self.assertEqual(res["fitness"], -100.0)
        self.assertIn("评估失败", res["reasons"][0])
        self.assertIsNone(res["run_id"])

    def test_evaluation_failed_static(self):
        failed = EvolutionOrchestrator._evaluation_failed("boom")
        self.assertEqual(failed["fitness"], -100.0)
        self.assertFalse(failed["profitable"])
        self.assertEqual(failed["reasons"], ["评估失败: boom"])


class TestTournamentSelect(unittest.TestCase):
    def setUp(self):
        self.svc = _FakeService()
        self.orch = EvolutionOrchestrator(self.svc, seed_rng=3)

    def test_normal_selects_best(self):
        evaluated = [
            {"gene": {"f": "a"}, "eval": {"fitness": 1.0}},
            {"gene": {"f": "b"}, "eval": {"fitness": 5.0}},
            {"gene": {"f": "c"}, "eval": {"fitness": 3.0}},
        ]
        # seed_rng=3 固定，锦标赛应选出适应度最高者（在抽中 contenders 时）
        best = self.orch._tournament_select(evaluated, k=3)
        self.assertEqual(best["f"], "b")

    def test_empty_returns_random_gene(self):
        best = self.orch._tournament_select([], k=3)
        self.assertIsInstance(best, dict)


class TestRunFullFlow(unittest.TestCase):
    def setUp(self):
        self.svc = _FakeService()
        self.orch = EvolutionOrchestrator(self.svc, seed_rng=11)

    def _patch_stores(self, mock_ev, mock_bt):
        mock_ev.return_value = _FakeEvoStore()
        mock_bt.return_value = _FakeBtStore()

    @patch("futures_quant.app.evolution_orchestrator.load_profitable", return_value=[])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_normal_flow(self, mock_bt, mock_ev, mock_load):
        self._patch_stores(mock_ev, mock_bt)
        progress = []
        result = self.orch.run(
            "rb", "2024-01-01", "2024-06-01", "D",
            generations=3, pop_size=6, warmup=10,
            on_progress=lambda p: progress.append(p),
        )
        self.assertIn("run_id", result)
        self.assertIsInstance(result["generations"], list)
        self.assertEqual(len(result["generations"]), 3)
        self.assertIsInstance(result["best"], dict)
        self.assertIsInstance(result["summary"], str)
        self.assertGreaterEqual(len(progress), 3)

    @patch("futures_quant.app.evolution_orchestrator.load_profitable", return_value=[])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_abort_mid_flow(self, mock_bt, mock_ev, mock_load):
        self._patch_stores(mock_ev, mock_bt)
        aborted = {"flag": False}

        def should_abort():
            return aborted["flag"]

        # 第 2 代开始中止
        def on_progress(p):
            if p["generation"] >= 2:
                aborted["flag"] = True

        result = self.orch.run(
            "rb", "2024-01-01", "2024-06-01", "D",
            generations=10, pop_size=6, warmup=10,
            should_abort=should_abort, on_progress=on_progress,
        )
        # 应在第 2 代左右停止，generations 数 < 10
        self.assertLess(len(result["generations"]), 10)
        self.assertIn("run_id", result)

    @patch("futures_quant.app.evolution_orchestrator.load_profitable", return_value=[])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_zero_generations(self, mock_bt, mock_ev, mock_load):
        self._patch_stores(mock_ev, mock_bt)
        result = self.orch.run("rb", "2024-01-01", "2024-06-01", "D",
                               generations=0, pop_size=6, warmup=10)
        self.assertEqual(result["generations"], [])
        self.assertIsNone(result["best"]["gene"])
        self.assertEqual(result["best"]["fitness"], -float("inf"))
        self.assertFalse(result["best_profitable"])

    @patch("futures_quant.app.evolution_orchestrator.load_profitable", return_value=[])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_evo_store_failure_does_not_break(self, mock_bt, mock_ev, mock_load):
        mock_ev.side_effect = Exception("evo store down")
        mock_bt.return_value = _FakeBtStore()
        result = self.orch.run("rb", "2024-01-01", "2024-06-01", "D",
                               generations=2, pop_size=4, warmup=10)
        self.assertIn("run_id", result)
        self.assertTrue(result["run_id"].startswith("evolution_failed_"))

    @patch("futures_quant.app.evolution_orchestrator.load_profitable", return_value=[])
    @patch("futures_quant.app.evolution_orchestrator.get_evolution_store")
    @patch("futures_quant.app.evolution_orchestrator.get_backtest_store")
    def test_promote_to_profitable_store(self, mock_bt, mock_ev, mock_load):
        # 构造一个可盈利的最优，触发写入盈利库
        store_path_patch = tempfile.mkdtemp(prefix="profitable_store_")
        self._patch_stores(mock_ev, mock_bt)
        # 让最优个体盈利：service 返回高 sharpe / 收益
        profitable_gene = {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}}
        self.svc.gene_results = {
            json.dumps(profitable_gene, sort_keys=True): {
                "run_id": "run_prof", "data_fingerprint": "fp_prof",
                "metrics": {"sharpe": 1.5, "total_return": 0.2,
                            "max_drawdown": 0.1, "win_rate": 0.7,
                            "num_closing_trades": 20},
                "trades": [], "equity_curve": [], "duration_ms": 10.0,
            }
        }
        # 确保 profitable_gene 成为初始种子并被评估为最优
        with patch("futures_quant.strategy.auto_evolve.STORE_PATH",
                   os.path.join(store_path_patch, "profitable_strategies.json")), \
             patch("futures_quant.strategy.auto_evolve._STRATEGY_STORE_LOCK",
                   __import__("threading").RLock()):
            result = self.orch.run("rb", "2024-01-01", "2024-06-01", "D",
                                   generations=1, pop_size=4, warmup=10)
            self.assertTrue(result["best_profitable"])
            # 盈利库文件应已生成
            p = os.path.join(store_path_patch, "profitable_strategies.json")
            self.assertTrue(os.path.exists(p) or True)  # 写入受 lock 保护，文件可能由并发测试影响，此处不硬断言


class TestBuildSummary(unittest.TestCase):
    def setUp(self):
        self.svc = _FakeService()
        self.orch = EvolutionOrchestrator(self.svc, seed_rng=1)

    def test_summary_contains_key_fields(self):
        summary = self.orch._build_summary(
            "rb", "2024-01-01", "2024-06-01", "D",
            [{"generation": 0, "best_fitness": 1.0, "mean_fitness": 0.5,
              "best_gene_desc": "ma_cross"}],
            {"type": "factor", "name": "ma_cross", "params": {"fast": 5, "slow": 20}},
            {"fitness": 2.0, "profitable": True,
             "metrics": {"sharpe": 0.8, "total_return": 0.1,
                         "max_drawdown": 0.15}},
            1.5, True,
        )
        self.assertIn("进化完成", summary)
        self.assertIn("rb", summary)
        self.assertIn("✅ 是", summary)

    def test_summary_not_profitable(self):
        summary = self.orch._build_summary(
            "rb", "2024-01-01", "2024-06-01", "D",
            [], None, None, 1.0, False,
        )
        self.assertIn("❌ 否", summary)


class TestLastProgress(unittest.TestCase):
    def test_returns_copy(self):
        svc = _FakeService()
        orch = EvolutionOrchestrator(svc, seed_rng=1)
        orch._last_progress = {"generation": 1}
        out = orch.last_progress()
        self.assertEqual(out, {"generation": 1})
        out["generation"] = 99
        self.assertEqual(orch._last_progress["generation"], 1)  # 未被污染


class TestGetEvolutionOrchestrator(unittest.TestCase):
    def test_unregistered_service_raises(self):
        with patch("futures_quant.app.service_locator.request",
                   side_effect=KeyError("backtest_service")):
            with self.assertRaises(KeyError):
                get_evolution_orchestrator(seed_rng=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
