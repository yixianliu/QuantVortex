"""进化编排器：把「遗传算法 + 回测统一入口 + 种子池沉淀」串成可落地的自我进化流水线。

核心问题（M4.6 定位）：
    auto_evolve.py 里的 GA 进化评估直连 Backtester.run，绕过 BacktestService 的
    runner.execute 路径，导致进化结果没有 run_id / data_fingerprint / result_hash，
    无法复跑校验；初始种群每次从零随机生成，盈利策略库 + 进化历史里的优质基因
    完全没有作为种子注入，进化效率低且不沉淀。

本模块做三件事：
    ① 统一进化评估入口：所有基因评估走 BacktestService.run_backtest_with_gene，
       让进化结果天然具备 run_id / 指纹 / 代码版本，可复跑可追溯；
    ② 种子池加载：从 data/auto_strategies/profitable_strategies.json +
       data/evolution/*.json + backtest_store.evolve_history 三个来源取 top-N
       优质基因作为初始种群的一部分，剩余随机填充；
    ③ 结果双写：进化档案 → EvolutionStore.save_run()（逐代 population + 收敛曲线），
       最优个体 → BacktestService.persist_result()（可追溯回测记录）。

诚实声明：合成行情下的进化结论仅验证流水线有效性，不可外推到真实市场。
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import threading
import time
import traceback
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..config.settings import Config
from ..data.base import DataFeed
from ..storage.backtest_store import BacktestStore, get_backtest_store
from ..storage.evolution_store import EvolutionStore, get_evolution_store
from ..strategy.auto_evolve import (
    PROFIT_RULES,
    describe_gene,
    fitness,
    is_profitable,
    gene_signature,
    load_profitable,
    random_gene,
    save_profitable,
)

logger = logging.getLogger(__name__)

# 种子池来源权重（盈利库 > 进化历史 > 从零随机）
SEED_POOL_WEIGHTS = {
    "profitable_store": 0.50,  # 50% 从盈利策略库取
    "evolution_history": 0.30,  # 30% 从进化历史取
    "random_fallback": 0.20,  # 20% 从零随机（保证多样性）
}

# 单品种单次进化至少要多少历史盈利种子才不全靠随机
MIN_SEEDS_FROM_HISTORY = 4


class EvolutionOrchestrator:
    """进化编排器：统一入口、种子池加载、GA 循环编排、结果双写。

    参数:
        service: BacktestService 实例。必需，所有基因评估统一走它。
        seed_rng: 随机种子（可复现）。None 则用时间戳。
    """

    def __init__(
        self,
        service: Any,
        seed_rng: Optional[int] = None,
    ) -> None:
        self.service = service
        self.rng = random.Random(seed_rng)
        self._lock = threading.Lock()
        self._last_progress: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 种子池加载
    # ------------------------------------------------------------------
    def load_seed_pool(self, symbol: str, max_seeds: int = 12) -> List[Dict[str, Any]]:
        """从盈利策略库 + 进化历史收集同品种优质基因，不足时用随机填充。

        返回 list[gene_dict]，已按权重混合。
        """
        if max_seeds <= 0:
            return []

        profitable_seeds = self._seeds_from_profitable_store(
            symbol, int(max_seeds * SEED_POOL_WEIGHTS["profitable_store"])
        )
        evolve_seeds = self._seeds_from_evolution_history(
            symbol, int(max_seeds * SEED_POOL_WEIGHTS["evolution_history"])
        )

        seeds = profitable_seeds + evolve_seeds
        # 去重（按基因签名）
        seen = set()
        deduped: List[Dict[str, Any]] = []
        for g in seeds:
            sig = gene_signature(g)
            if sig not in seen:
                seen.add(sig)
                deduped.append(g)

        # 随机填充剩余种子（保证基因多样性）
        random_slots = max(0, max_seeds - len(deduped))
        for _ in range(random_slots):
            g = random_gene(self.rng)
            sig = gene_signature(g)
            if sig not in seen:
                seen.add(sig)
                deduped.append(g)

        return deduped[:max_seeds]

    def _seeds_from_profitable_store(self, symbol: str, n: int) -> List[Dict[str, Any]]:
        """从 data/auto_strategies/profitable_strategies.json 取同品种最优策略的基因。"""
        if n <= 0:
            return []
        try:
            all_strategies = load_profitable(limit=200, sort_by="fitness")
        except Exception as e:  # noqa: BLE001
            logger.warning("读取盈利策略库失败：%s", e)
            return []
        out: List[Dict[str, Any]] = []
        for s in all_strategies:
            if s.get("symbol") and symbol and s["symbol"] != symbol:
                continue
            gene = s.get("gene")
            if not gene:
                continue
            out.append(dict(gene))
            if len(out) >= n:
                break
        return out

    def _seeds_from_evolution_history(self, symbol: str, n: int) -> List[Dict[str, Any]]:
        """从 data/evolution/*.json + BacktestStore.evolve_history 取同品种最优基因。"""
        if n <= 0:
            return []
        out: List[Dict[str, Any]] = []

        # 1) 从 EvolutionStore（data/evolution/）
        try:
            store = get_evolution_store()
            for run_id in [r.get("run_id") for r in store.list_runs()[:10]]:
                try:
                    data = store.load(run_id)
                except Exception:
                    continue
                best = data.get("best") or {}
                gene = (best.get("genome") or {}).get("strategy") or best.get("gene")
                if not gene:
                    continue
                out.append(dict(gene))
                if len(out) >= n:
                    break
        except Exception as e:  # noqa: BLE001
            logger.warning("从 EvolutionStore 加载种子失败：%s", e)

        # 2) 从 BacktestStore.evolve_history（阶段 8 落库的进化历史）
        if len(out) < n:
            try:
                bt_store = get_backtest_store()
                for row in bt_store.recent_history(limit=50):
                    if symbol and row.get("symbol") != symbol:
                        continue
                    gene_json = row.get("gene_json")
                    if not gene_json:
                        continue
                    try:
                        gene = json.loads(gene_json)
                        out.append(gene)
                    except Exception:
                        continue
                    if len(out) >= n:
                        break
            except Exception as e:  # noqa: BLE001
                logger.warning("从 BacktestStore 加载种子失败：%s", e)

        return out

    # ------------------------------------------------------------------
    # 统一进化评估入口（关键：走 BacktestService 统一路径）
    # ------------------------------------------------------------------
    def _evaluate_gene(
        self,
        gene: Dict[str, Any],
        symbol: str,
        start: str,
        end: str,
        period: str,
        warmup: int = 60,
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """用 BacktestService.run_backtest_with_gene 跑一次基因评估。

        统一路径保证：返回值天然携带 run_id / data_fingerprint / 代码版本，
        与手动回测 / 参数扫描 / 复跑校验的结果口径完全一致。

        返回:
            {
                "metrics": dict,
                "fitness": float,
                "profitable": bool,
                "reasons": list[str],
                "run_id": str | None,
                "data_fingerprint": str | None,
                "trades": list,
                "equity_curve": list,
                "duration_ms": float | None,
            }
        """
        try:
            result = self.service.run_backtest_with_gene(
                symbol=symbol,
                start=start,
                end=end,
                gene=gene,
                period=period,
                warmup=warmup,
                generate_report=False,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("基因评估失败：%s", e)
            return self._evaluation_failed(reason=str(e))

        metrics = result.get("metrics") or {}
        fit = fitness(metrics, gene)
        prof, reasons = is_profitable(metrics)

        return {
            "metrics": metrics,
            "fitness": fit,
            "profitable": prof,
            "reasons": reasons,
            "run_id": result.get("run_id"),
            "data_fingerprint": result.get("data_fingerprint"),
            "trades": result.get("trades") or [],
            "equity_curve": result.get("equity_curve") or [],
            "duration_ms": result.get("duration_ms"),
        }

    @staticmethod
    def _evaluation_failed(reason: str) -> Dict[str, Any]:
        return {
            "metrics": {},
            "fitness": -100.0,
            "profitable": False,
            "reasons": [f"评估失败: {reason}"],
            "run_id": None,
            "data_fingerprint": None,
            "trades": [],
            "equity_curve": [],
            "duration_ms": None,
        }

    # ------------------------------------------------------------------
    # GA 主循环
    # ------------------------------------------------------------------
    def run(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "D",
        *,
        generations: int = 10,
        pop_size: int = 12,
        warmup: int = 60,
        elites: int = 2,
        should_abort: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """执行一次完整的自我进化流水线。

        参数:
            symbol: 合约代码
            start / end: 回测区间（YYYY-MM-DD）
            period: K线周期
            generations: 进化代数
            pop_size: 每代种群大小
            warmup: 预热根数
            elites: 精英保留数量
            should_abort: 协作式中断谓词（返回 True 中止）
            on_progress: 进度回调（每代调用，dict 含代数 / 最优适应度 / 均值 / 当前最优描述）

        返回:
            {
                "run_id": 进化档案 ID（可通过 EvolutionStore.load 回看）,
                "generations": 逐代记录,
                "best": 最终最优个体,
                "best_profitable": bool,
                "summary": 中文摘要字符串,
            }
        """
        t0 = time.perf_counter()
        logger.info(
            "启动进化：symbol=%s 区间=%s~%s 周期=%s 代数=%d 种群=%d",
            symbol,
            start,
            end,
            period,
            generations,
            pop_size,
        )

        # ---- 1) 加载种子池填充初始种群 ----
        seeds = self.load_seed_pool(symbol, max_seeds=min(int(pop_size * 0.5), 8))
        pop: List[Dict[str, Any]] = list(seeds)
        seen_sigs = {gene_signature(g) for g in pop}
        while len(pop) < pop_size:
            g = random_gene(self.rng)
            sig = gene_signature(g)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                pop.append(g)

        generations_log: List[Dict[str, Any]] = []
        best_fitness_overall = -math.inf
        best_gene_overall: Optional[Dict[str, Any]] = None
        best_eval_overall: Optional[Dict[str, Any]] = None

        # ---- 2) 逐代进化 ----
        for gen in range(generations):
            if should_abort and should_abort():
                logger.info("进化在第 %d 代被用户中止", gen)
                break

            # 评估当前种群
            evaluated: List[Dict[str, Any]] = []
            for i, gene in enumerate(pop):
                if should_abort and should_abort():
                    break
                ev = self._evaluate_gene(
                    gene,
                    symbol,
                    start,
                    end,
                    period,
                    warmup=warmup,
                    should_abort=should_abort,
                )
                evaluated.append({"gene": gene, "eval": ev})

            # 按适应度排序
            evaluated.sort(key=lambda x: x["eval"]["fitness"], reverse=True)
            scores = [x["eval"]["fitness"] for x in evaluated]
            mean_fitness = sum(scores) / len(scores) if scores else -1e9
            best_this = evaluated[0]
            best_fit_this = best_this["eval"]["fitness"]

            # 更新全局最优
            if best_fit_this > best_fitness_overall:
                best_fitness_overall = best_fit_this
                best_gene_overall = best_this["gene"]
                best_eval_overall = best_this["eval"]

            # 逐代记录
            gen_log = {
                "generation": gen,
                "best_fitness": best_fit_this,
                "mean_fitness": mean_fitness,
                "best_gene_desc": describe_gene(best_this["gene"]),
                "best_metrics": best_this["eval"]["metrics"],
                "population": [
                    {
                        "signature": gene_signature(x["gene"]),
                        "fitness": x["eval"]["fitness"],
                        "profitable": x["eval"]["profitable"],
                    }
                    for x in evaluated
                ],
            }
            generations_log.append(gen_log)

            # 进度回调
            progress_info = {
                "generation": gen,
                "total_generations": generations,
                "best_fitness": best_fit_this,
                "mean_fitness": mean_fitness,
                "best_desc": best_this["eval"]["metrics"].get("sharpe", "--"),
                "symbol": symbol,
                "period": period,
                "best_profitable": best_this["eval"]["profitable"],
            }
            self._last_progress = progress_info
            if on_progress:
                try:
                    on_progress(progress_info)
                except Exception:
                    pass

            # 生成下一代（精英保留 + 锦标赛）
            elites_list = evaluated[:elites]
            next_pop: List[Dict[str, Any]] = [e["gene"] for e in elites_list]
            while len(next_pop) < pop_size:
                pa = self._tournament_select(evaluated)
                pb = self._tournament_select(evaluated)
                if self.rng.random() < 0.5:
                    from ..strategy.auto_evolve import crossover, mutate

                    child = crossover(pa, pb, self.rng)
                    child = mutate(child, self.rng)
                else:
                    from ..strategy.auto_evolve import mutate

                    child = mutate(self.rng.choice([pa, pb]), self.rng)
                next_pop.append(child)
            pop = next_pop

        # ---- 3) 结果双写 ----
        duration_s = time.perf_counter() - t0
        run_id = self._persist_evolution_run(
            symbol=symbol,
            start=start,
            end=end,
            period=period,
            generations=generations,
            generations_log=generations_log,
            best_gene=best_gene_overall,
            best_eval=best_eval_overall,
            duration_s=duration_s,
        )

        # 最优个体：判定盈利并尝试写入盈利策略库
        best_profitable = False
        if best_eval_overall and best_gene_overall:
            best_profitable, reasons = is_profitable(best_eval_overall.get("metrics") or {})
            if best_profitable:
                try:
                    self._try_promote_to_profitable_store(
                        symbol, best_gene_overall, best_eval_overall
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning("写入盈利策略库失败：%s", e)

        summary = self._build_summary(
            symbol,
            start,
            end,
            period,
            generations_log,
            best_gene_overall,
            best_eval_overall,
            duration_s,
            best_profitable,
        )
        logger.info(
            "进化完成：run_id=%s 耗时=%.1fs 最优适应度=%.2f 盈利=%s",
            run_id,
            duration_s,
            best_fitness_overall,
            best_profitable,
        )

        return {
            "run_id": run_id,
            "generations": generations_log,
            "best": {
                "gene": best_gene_overall,
                "description": describe_gene(best_gene_overall) if best_gene_overall else "",
                "fitness": best_fitness_overall,
                "profitable": best_profitable,
                "metrics": (best_eval_overall or {}).get("metrics") or {},
                "run_id": (best_eval_overall or {}).get("run_id"),
                "data_fingerprint": (best_eval_overall or {}).get("data_fingerprint"),
            },
            "best_profitable": best_profitable,
            "summary": summary,
            "duration_s": round(duration_s, 2),
        }

    # ------------------------------------------------------------------
    # GA 辅助
    # ------------------------------------------------------------------
    def _tournament_select(self, evaluated: List[Dict[str, Any]], k: int = 3) -> Dict[str, Any]:
        """锦标赛选择：从 evaluated 中随机选 k 个，返回适应度最高的基因。"""
        if not evaluated:
            return random_gene(self.rng)
        n = len(evaluated)
        k_actual = min(k, n)
        contenders = self.rng.sample(range(n), k_actual)
        best_idx = max(contenders, key=lambda i: evaluated[i]["eval"]["fitness"])
        return evaluated[best_idx]["gene"]

    # ------------------------------------------------------------------
    # 结果持久化
    # ------------------------------------------------------------------
    def _persist_evolution_run(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str,
        generations: int,
        generations_log: List[Dict[str, Any]],
        best_gene: Optional[Dict[str, Any]],
        best_eval: Optional[Dict[str, Any]],
        duration_s: float,
    ) -> str:
        """进化档案 → EvolutionStore；最优回测记录 → BacktestStore。"""
        # 1) 进化档案（逐代 population + 收敛曲线）
        try:
            ev_store = get_evolution_store()
            run_id = ev_store.save_run(
                run_id=None,
                params={
                    "symbol": symbol,
                    "start": start,
                    "end": end,
                    "period": period,
                    "generations": generations,
                    "pop_size": len(generations_log[0]["population"]) if generations_log else 0,
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                    "duration_s": round(duration_s, 2),
                },
                generations=[
                    {
                        "generation": g["generation"],
                        "best_fitness": g["best_fitness"],
                        "mean_fitness": g["mean_fitness"],
                        "best_gene_desc": g["best_gene_desc"],
                        "population": g["population"],
                    }
                    for g in generations_log
                ],
                best={
                    "gene": best_gene,
                    "fitness": (best_eval or {}).get("fitness"),
                    "profitable": (best_eval or {}).get("profitable"),
                    "metrics": (best_eval or {}).get("metrics"),
                    "run_id": (best_eval or {}).get("run_id"),
                    "data_fingerprint": (best_eval or {}).get("data_fingerprint"),
                },
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("进化档案落盘失败：%s", e)
            run_id = f"evolution_failed_{int(time.time())}"

        # 2) 最优个体 → BacktestStore（可追溯回测记录）
        if best_eval and best_eval.get("run_id"):
            try:
                from ..backtest.runner import record_from_result

                bt_store = get_backtest_store()
                rec = record_from_result(
                    {
                        "run_id": best_eval["run_id"],
                        "metrics": best_eval.get("metrics") or {},
                        "params_snapshot": {
                            "data": {
                                "symbol": symbol,
                                "start": start,
                                "end": end,
                                "period": period,
                            },
                            "strategy": {
                                "name": "gene",
                                "params": {"gene": best_gene},
                                "description": describe_gene(best_gene) if best_gene else "",
                            },
                        },
                        "symbol": symbol,
                        "data_fingerprint": best_eval.get("data_fingerprint"),
                        "data_source": "evolution_engine",
                        "is_synthetic": True,
                        "duration_ms": best_eval.get("duration_ms"),
                    }
                )
                rec["note"] = (
                    f"进化最优代档案:evolution/{run_id} "
                    f"fitness={best_eval.get('fitness')} "
                    f"sharpe={(best_eval.get('metrics') or {}).get('sharpe', '--')}"
                )
                bt_store.save_run(rec)
            except Exception as e:  # noqa: BLE001
                logger.warning("最优回测记录落库失败：%s", e)

        return run_id

    def _try_promote_to_profitable_store(
        self,
        symbol: str,
        gene: Dict[str, Any],
        eval_result: Dict[str, Any],
    ) -> None:
        """最优盈利基因尝试写入盈利策略库（按品种分桶 + 适应度淘汰）。"""
        sig = gene_signature(gene)
        metrics = eval_result.get("metrics") or {}
        new_entry = {
            "signature": sig,
            "symbol": symbol,
            "gene": dict(gene),
            "fitness": eval_result.get("fitness"),
            "description": describe_gene(gene),
            "metrics": metrics,
            "run_id": eval_result.get("run_id"),
            "data_fingerprint": eval_result.get("data_fingerprint"),
            "found_at": datetime.now().isoformat(timespec="seconds"),
        }
        # 读 → 去重 → 加 → 写
        existing = load_profitable(limit=2000, sort_by="fitness")
        deduped = [s for s in existing if s.get("signature") != sig or s.get("symbol") != symbol]
        deduped.append(new_entry)
        # 按适应度降序，保留每品种前 PER_SYMBOL_KEEP 条，总体前 MAX_STORE 条
        deduped.sort(key=lambda x: x.get("fitness") or -1e9, reverse=True)
        by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        PER_SYMBOL_KEEP = 6
        for s in deduped:
            sym = s.get("symbol") or "__any__"
            by_symbol.setdefault(sym, [])
            if len(by_symbol[sym]) < PER_SYMBOL_KEEP:
                by_symbol[sym].append(s)
        trimmed: List[Dict[str, Any]] = []
        for sym, lst in by_symbol.items():
            trimmed.extend(lst)
        trimmed.sort(key=lambda x: x.get("fitness") or -1e9, reverse=True)
        MAX_STORE = 60
        trimmed = trimmed[:MAX_STORE]

        from ..strategy.auto_evolve import STORE_PATH, _STRATEGY_STORE_LOCK

        with _STRATEGY_STORE_LOCK:
            with open(STORE_PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 2, "strategies": trimmed}, f, ensure_ascii=False, indent=2)
        logger.info("盈利策略库更新：%s 新签名 %s，库内总计 %d 条", symbol, sig[:12], len(trimmed))

    # ------------------------------------------------------------------
    # 结果摘要
    # ------------------------------------------------------------------
    def _build_summary(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str,
        generations_log: List[Dict[str, Any]],
        best_gene: Optional[Dict[str, Any]],
        best_eval: Optional[Dict[str, Any]],
        duration_s: float,
        best_profitable: bool,
    ) -> str:
        """生成中文摘要，供 GUI 显示。"""
        metrics = (best_eval or {}).get("metrics") or {}
        gen_count = len(generations_log)
        initial_fit = generations_log[0]["best_fitness"] if generations_log else 0
        final_fit = (best_eval or {}).get("fitness", 0)
        improvement = final_fit - initial_fit if gen_count > 0 else 0

        parts = [
            f"进化完成 · {symbol} · {period}",
            f"区间 {start} ~ {end}",
            f"代数 {gen_count} · 耗时 {duration_s:.1f}s",
        ]
        if best_gene:
            parts.append(f"最优策略：{describe_gene(best_gene)}")
        parts.append(f"适应度 {final_fit:.2f}（提升 {improvement:+.2f}）")
        if metrics:
            sharpe = metrics.get("sharpe", "--")
            tr = metrics.get("total_return", "--")
            dd = metrics.get("max_drawdown", "--")
            parts.append(
                f"总收益 {(_pct(tr) if tr is not None else '--')} · "
                f"夏普 {sharpe} · 最大回撤 {(_pct(dd) if dd is not None else '--')}"
            )
        parts.append(f"盈利判定：{'✅ 是' if best_profitable else '❌ 否'}")
        if not best_profitable and best_eval:
            reasons = best_eval.get("reasons") or []
            if reasons:
                parts.append(f"未达标：{'，'.join(reasons[:3])}")

        return " | ".join(parts)

    # ------------------------------------------------------------------
    # 最近进度查询（UI 轮询用）
    # ------------------------------------------------------------------
    def last_progress(self) -> Dict[str, Any]:
        return dict(self._last_progress)


def _pct(v: Optional[float]) -> str:
    if v is None:
        return "--"
    return f"{v * 100:+.2f}%"


# ---------------------------------------------------------------------------
# 便捷工厂：从全局 ServiceLocator 构造 EvolutionOrchestrator
# ---------------------------------------------------------------------------
def get_evolution_orchestrator(seed_rng: Optional[int] = None) -> EvolutionOrchestrator:
    """从 ServiceLocator 取 backtest_service 构造编排器。

    未注册时抛出 KeyError，由调用方决定是否回退。
    """
    from .service_locator import request

    service = request("backtest_service")
    return EvolutionOrchestrator(service, seed_rng=seed_rng)


__all__ = [
    "EvolutionOrchestrator",
    "get_evolution_orchestrator",
    "SEED_POOL_WEIGHTS",
    "MIN_SEEDS_FROM_HISTORY",
]
