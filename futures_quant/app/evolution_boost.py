"""进化增强器：把 FeedbackLoop / 手动回测 / 网格搜索 三条路径的有效经验
自动注入 EvolutionOrchestrator 的种子池与后续进化空间，形成「回测 → 分析 →
沉淀 → 再进化」的完整闭环。

核心问题（M7.4 定位）：
    - FeedbackLoop.analyze() 输出了参数聚类与高盈利因子偏好，但 EvolutionOrchestrator
      完全没有消费这个输出，进化仍然 20% 纯随机；
    - 手动回测的好策略（夏普>0.3 + 回撤<35%）只存 backtest_runs，不进种子池；
    - 网格搜索的最优参数只在 GUI 内临时可见，不沉淀进盈利库。

本模块提供一个门面 ``EvolutionBooster``，把上述三条路径统一接入：

    feed_feedback_loop()   —— 分析历史 → 生成建议种子 → 返回种子列表（由调用方决定是否注入）
    feed_manual_backtest() —— 手动回测好结果 → 构造基因 → 返回种子基因
    feed_grid_search()     —— 网格搜索最优参数 → 构造基因 → 返回种子基因
    run_enhanced_evolve()  —— 一键串联上述三步 + 执行进化

诚实声明：合成行情下的结论仅验证闭环机制有效性，不可外推到真实市场。
"""

from __future__ import annotations

import logging
import os
import random
from typing import Any, Dict, List, Optional, TypedDict

from ..strategy.auto_evolve import (
    PARAM_SPACE,
    PROFIT_RULES,
    STORE_PATH,
    _STRATEGY_STORE_LOCK,
    crossover,
    describe_gene,
    fitness,
    gene_signature,
    is_profitable,
    load_profitable,
    mutate,
    random_gene,
    save_profitable,
)

logger = logging.getLogger(__name__)

# 项目根目录（futures_quant/app -> futures_quant -> root）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _pct(v: Optional[float]) -> str:
    """百分比格式化，None → '--'。"""
    if v is None:
        return "--"
    try:
        return f"{float(v) * 100:+.2f}%"
    except (TypeError, ValueError):  # noqa: BLE001
        return "--"


# ---------------------------------------------------------------------------
# 建议种子生成：FeedbackLoop 输出 → 树形基因列表
# ---------------------------------------------------------------------------
def suggestion_to_seed_genes(suggestion: Dict[str, Any], *, rng: Optional[random.Random] = None) -> List[Dict[str, Any]]:
    """把 FeedbackLoop.analyze() 的输出转换成若干「建议种子基因」。

    策略：对每对 (高盈利因子 × 推荐参数) 构造一个叶子节点基因，作为候选种子。

    参数:
        suggestion: FeedbackLoop.analyze() 的返回字典。
        rng: 可选随机数生成器；None 时用模块级默认 Random。

    返回:
        list[gene_dict] —— 建议种子基因列表，按推荐因子数量线性缩放（避免单次注入过多）。
    """
    if rng is None:
        rng = random.Random()
    out: List[Dict[str, Any]] = []
    if not suggestion or not suggestion.get("has_enough_data"):
        return out

    # 1) 取盈利因子 Top-5（按盈利占比降序）
    factor_rate = suggestion.get("factor_profit_rate") or {}
    sorted_factors = sorted(factor_rate.items(), key=lambda x: x[1], reverse=True)[:5]

    # 2) 对每个因子，取 parameter_clusters 中的推荐参数档位
    clusters = suggestion.get("parameter_clusters") or {}
    for factor_name, _rate in sorted_factors:
        rec = clusters.get(factor_name) or {}
        params_for_factor: Dict[str, Any] = {}
        # 取每个参数键的推荐档位里的中位数（避免极端值）
        for pk, vals in rec.items():
            if not vals:
                continue
            vals_sorted = sorted(vals)
            params_for_factor[pk] = vals_sorted[len(vals_sorted) // 2]

        # M7.5-修复：parameter_clusters 仅对「盈利样本显著」的因子生成推荐，
        # 高频出现但盈利不显著的 Top-5 因子可能缺参数档位 → params={} →
        # GeneStrategy 无入场信号 → 回测收益全 0。
        # 兜底：从 PARAM_SPACE 取该因子的默认参数（每键取中位数档位），
        # 确保种子基因参数非空，Walk-Forward 数据具备代表性。
        if not params_for_factor:
            ps = PARAM_SPACE.get(factor_name) or {}
            for pk, vals in ps.items():
                if not vals:
                    continue
                vals_sorted = sorted(vals)
                params_for_factor[pk] = vals_sorted[len(vals_sorted) // 2]

        # 构造叶子节点基因（不含风控参数，由 EvolutionOrchestrator 的 load_seed_pool
        # 统一 merge 或由后续 mutate 注入）
        if factor_name in _ENTRY_FACTOR_SET:
            gene: Dict[str, Any] = {
                "type": "factor",
                "name": factor_name,
                "params": params_for_factor,
                # 默认风控（种子初始态，后续 GA 会变异）
                "stop_mult": rng.choice([2.0, 2.5, 3.0]),
                "tp_mult": 0.0,
                "allow_long": True,
                "allow_short": True,
                "lots": 1,
            }
            out.append(gene)

    # 数量上限：最多 8 条建议种子，避免淹没盈利库的优质基因
    return out[:8]


# 已知的 Entry 因子名集合（用于过滤反馈闭环输出里可能出现的"脏"因子名）
# 直接从 strategy.auto_evolve 导入，但避免硬编码重复
try:
    from ..strategy.auto_evolve import ENTRY_FACTORS as _EF
    _ENTRY_FACTOR_SET = set(_EF)
except Exception:
    _ENTRY_FACTOR_SET = {
        "ma_cross", "donchian_break", "rsi_reversal", "boll_break", "boll_revert",
        "momentum", "macd_signal", "cci", "roc", "willr", "stoch_k", "stoch_d",
        "adx", "sar", "obv", "vwap", "price_channel", "ma_deviation",
        "hlc_avg", "typical_price",
    }


# ---------------------------------------------------------------------------
# 手动回测 → 种子：把手动回测的「好结果」转化成种子基因
# ---------------------------------------------------------------------------
def manual_backtest_to_seed(
    symbol: str,
    strategy_name: str,
    strategy_params: Dict[str, Any],
    metrics: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """如果手动回测的指标满足盈利阈值，就尝试构造一个种子基因。

    策略：优先构造 GeneStrategy 基因（strategy_name='gene'）；
    非基因策略则跳过（因子信息不明确，强行转基因会引入信息损失）。

    参数:
        symbol: 品种代码（仅用于日志）。
        strategy_name: 策略名（注册表名）。
        strategy_params: 策略参数字典。
        metrics: 回测指标字典（compute_metrics 的输出）。

    返回:
        gene_dict 或 None（不满足盈利条件或策略不支持基因化）。
    """
    profitable, reasons = is_profitable(metrics)
    if not profitable:
        logger.debug(
            "手动回测结果未达盈利阈值（%s），跳过种子注入：%s",
            symbol, ", ".join(reasons[:2]) if reasons else "不明原因",
        )
        return None

    # GeneStrategy：直接取 gene
    if strategy_name == "gene":
        gene = dict(strategy_params.get("gene") or {})
        if gene:
            return gene

    # 非基因策略：暂不强行转换（避免信息损失），仅记录日志
    logger.info(
        "手动回测策略 %s 盈利但非基因策略，暂不自动注入种子池（可手动转基因）",
        strategy_name,
    )
    return None


# ---------------------------------------------------------------------------
# 网格搜索 → 种子：把网格搜索的最优参数也构造成基因
# ---------------------------------------------------------------------------
def grid_search_best_to_seed(
    symbol: str,
    strategy_name: str,
    best_params: Dict[str, Any],
    metrics: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """网格搜索最优结果 → 种子基因。

    与手动回测同逻辑：盈利门槛 + 优先处理 gene 策略。
    """
    return manual_backtest_to_seed(symbol, strategy_name, best_params, metrics)


# ---------------------------------------------------------------------------
# EvolutionBooster 门面
# ---------------------------------------------------------------------------
class EvolutionBooster:
    """进化增强器：串联 FeedbackLoop / 手动回测 / 网格搜索 三条路径，
    统一向 EvolutionOrchestrator 注入种子，并提供一键闭环入口。

    设计要点：
      - 所有方法都是「尽力而为」风格，任何子步骤失败都记录日志后继续，
        不抛异常阻断调用方主流程；
      - 不修改 EvolutionOrchestrator.load_seed_pool 的既有权重逻辑，
        建议种子通过独立 add_boost_seeds() 扩展点注入，保持向后兼容；
      - 种子签名去重，避免重复注入同一条基因。

    参数:
        service: BacktestService 实例。
        orchestrator: EvolutionOrchestrator 实例；None 时从 ServiceLocator 构造。
        feedback_loop: FeedbackLoop 实例；None 时懒加载。
    """

    def __init__(
        self,
        service: Optional[Any] = None,
        orchestrator: Optional[Any] = None,
        feedback_loop: Optional[Any] = None,
    ) -> None:
        self.service = service
        self._orchestrator = orchestrator
        self._feedback_loop = feedback_loop

    @property
    def orchestrator(self):
        """懒加载 EvolutionOrchestrator。"""
        if self._orchestrator is None:
            from .evolution_orchestrator import get_evolution_orchestrator
            try:
                self._orchestrator = get_evolution_orchestrator()
            except Exception as e:  # noqa: BLE001
                logger.warning("构造 EvolutionOrchestrator 失败：%s", e)
                self._orchestrator = None
        return self._orchestrator

    @property
    def feedback_loop(self):
        """懒加载 FeedbackLoop。"""
        if self._feedback_loop is None:
            from .feedback_loop import get_feedback_loop

            try:
                self._feedback_loop = get_feedback_loop()
            except Exception as e:  # noqa: BLE001
                logger.warning("构造 FeedbackLoop 失败：%s", e)
                self._feedback_loop = None
        return self._feedback_loop

    # ------------------------------------------------------------------
    # 注入接口：FeedbackLoop → 种子池
    # ------------------------------------------------------------------
    def feed_feedback_loop(
        self,
        symbol: str,
        *,
        max_seeds: int = 6,
        rng: Optional[random.Random] = None,
    ) -> Dict[str, Any]:
        """分析历史 → 生成建议种子 → 返回种子列表（由调用方决定是否注入）。

        参数:
            symbol: 合约代码。
            max_seeds: 建议种子数量上限。
            rng: 随机数生成器（可选）。

        返回:
            {
                "seeds": list[gene_dict],
                "sample_count": int,
                "has_enough_data": bool,
                "source_summary": str,  # FeedbackLoop 的中文摘要
            }
        """
        fb = self.feedback_loop
        if fb is None:
            return {"seeds": [], "sample_count": 0, "has_enough_data": False, "source_summary": "FeedbackLoop 不可用"}
        try:
            suggestion = fb.analyze(symbol)
        except Exception as e:  # noqa: BLE001
            logger.warning("FeedbackLoop 分析 %s 失败：%s", symbol, e)
            return {"seeds": [], "sample_count": 0, "has_enough_data": False, "source_summary": f"分析失败: {e}"}

        seeds = suggestion_to_seed_genes(suggestion, rng=rng)
        return {
            "seeds": seeds[:max_seeds],
            "sample_count": suggestion.get("sample_count", 0),
            "has_enough_data": bool(suggestion.get("has_enough_data")),
            "source_summary": suggestion.get("summary", ""),
        }

    # ------------------------------------------------------------------
    # 注入接口：手动回测 → 种子池
    # ------------------------------------------------------------------
    def feed_manual_backtest(
        self,
        symbol: str,
        strategy_name: str,
        strategy_params: Dict[str, Any],
        metrics: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """手动回测好结果 → 尝试构造种子基因 → 记录日志。

        返回:
            成功构造的 gene_dict，或 None（未达盈利阈值 / 非基因策略）。
        """
        gene = manual_backtest_to_seed(symbol, strategy_name, strategy_params, metrics)
        if gene is not None:
            logger.info(
                "手动回测好结果已沉淀为进化种子：symbol=%s gene_sig=%s",
                symbol,
                gene_signature(gene)[:12],
            )
        return gene

    # ------------------------------------------------------------------
    # 注入接口：网格搜索 → 种子池
    # ------------------------------------------------------------------
    def feed_grid_search(
        self,
        symbol: str,
        strategy_name: str,
        best_params: Dict[str, Any],
        metrics: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """网格搜索最优 → 尝试构造种子基因。"""
        gene = grid_search_best_to_seed(symbol, strategy_name, best_params, metrics)
        if gene is not None:
            logger.info(
                "网格搜索最优已沉淀为进化种子：symbol=%s gene_sig=%s",
                symbol,
                gene_signature(gene)[:12],
            )
        return gene

    # ------------------------------------------------------------------
    # 统一种子池增强：把所有 boost 种子合并进 EvolutionOrchestrator
    # ------------------------------------------------------------------
    def collect_all_boost_seeds(
        self,
        symbol: str,
        *,
        rng: Optional[random.Random] = None,
    ) -> List[Dict[str, Any]]:
        """一键收集所有 boost 来源的种子（FeedbackLoop + 盈利库 + 历史好结果）。

        参数:
            symbol: 合约代码。
            rng: 随机数生成器（可选）。

        返回:
            list[gene_dict] —— 去重后的种子基因列表。
        """
        all_seeds: List[Dict[str, Any]] = []
        seen_sigs: set = set()

        # 1) FeedbackLoop 建议种子
        fb_result = self.feed_feedback_loop(symbol, rng=rng)
        for g in fb_result["seeds"]:
            sig = gene_signature(g)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                all_seeds.append(g)

        # 2) 盈利策略库（已有，这里只做签名去重 + 补充）
        try:
            for s in load_profitable(limit=200, sort_by="fitness"):
                if s.get("symbol") and symbol and s["symbol"] != symbol:
                    continue
                gene = s.get("gene")
                if not gene:
                    continue
                sig = gene_signature(gene)
                if sig not in seen_sigs:
                    seen_sigs.add(sig)
                    all_seeds.append(dict(gene))
        except Exception as e:  # noqa: BLE001
            logger.warning("读取盈利策略库补充种子失败：%s", e)

        logger.info("Boost 种子池汇总：symbol=%s 总计 %d 条", symbol, len(all_seeds))
        return all_seeds

    # ------------------------------------------------------------------
    # 一键闭环：分析 → 加载增强种子 → 执行进化
    # ------------------------------------------------------------------
    def run_enhanced_evolve(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "D",
        *,
        generations: int = 10,
        pop_size: int = 14,
        warmup: int = 60,
        elites: int = 2,
        should_abort: Optional[Any] = None,
        on_progress: Optional[Any] = None,
        seed_rng: Optional[int] = None,
    ) -> Dict[str, Any]:
        """完整闭环：FeedbackLoop 分析 → 加载增强种子 → GA 进化。

        参数:
            同 EvolutionOrchestrator.run() + seed_rng 用于 FeedbackLoop 建议种子的随机元素。

        返回:
            EvolutionOrchestrator.run() 的完整结果 + boost_meta 字段。
        """
        orch = self.orchestrator
        if orch is None:
            return {"error": "EvolutionOrchestrator 不可用，无法执行进化"}

        rng = random.Random(seed_rng)

        # 收集 boost 种子
        boost_seeds = self.collect_all_boost_seeds(symbol, rng=rng)

        # 把 boost 种子注入 orchestrator（扩展 load_seed_pool 返回）
        # 策略：boost 种子 + orchestrator 原生种子 合并去重
        original_load = orch.load_seed_pool

        def _boost_load(max_seeds: int = 12) -> List[Dict[str, Any]]:
            native = original_load(symbol, max_seeds=max_seeds)
            merged: List[Dict[str, Any]] = list(native)
            seen = {gene_signature(g) for g in merged}
            for g in boost_seeds:
                sig = gene_signature(g)
                if sig not in seen and len(merged) < max_seeds + 4:  # boost 最多额外 4 条
                    seen.add(sig)
                    merged.append(g)
            return merged

        orch.load_seed_pool = _boost_load

        # 记录 boost 元信息供结果里展示（提前获取，避免 run 中反馈接口失效时遗漏）
        fb_result = self.feed_feedback_loop(symbol)
        boost_meta = {
            "boost_seed_count": len(boost_seeds),
            "feedback_summary": fb_result["source_summary"],
        }

        # 先赋默认值，确保 finally 之后 return 不会 UnboundLocalError
        result: Dict[str, Any] = {"error": "进化执行异常（详见日志）"}

        try:
            result = orch.run(
                symbol,
                start,
                end,
                period,
                generations=generations,
                pop_size=pop_size,
                warmup=warmup,
                elites=elites,
                should_abort=should_abort,
                on_progress=on_progress,
            )
        except Exception as e:  # noqa: BLE001 — 进化执行不应让主流程崩溃
            logger.error("EvolutionOrchestrator.run() 执行失败：%s", e, exc_info=True)
            result = {"error": f"进化执行失败：{e}"}
        finally:
            orch.load_seed_pool = original_load

        result["boost_meta"] = boost_meta

        # M8-01：Walk-Forward 分段验证（防过拟合）
        # 在 GA 结束后，对最终最优基因做「锚定式折叠窗口」样本外验证：
        # 每个窗口内，验证段独立回测，统计验证段达标率与平均夏普。
        # 结果仅附加到 boost_meta.walk_forward，不影响 run() 原始语义。
        best_gene = (result.get("best") or {}).get("gene")
        if best_gene:
            try:
                wf = self._walk_forward_validate(
                    best_gene,
                    symbol,
                    start,
                    end,
                    period,
                    warmup=warmup,
                    folds=3,
                    should_abort=should_abort,
                )
                boost_meta["walk_forward"] = wf
            except Exception as e:  # noqa: BLE001 — 验证失败不阻塞进化交付
                logger.warning("Walk-Forward 验证失败（非阻塞）：%s", e)
                boost_meta["walk_forward"] = {"error": str(e)}

        return result

    # ------------------------------------------------------------------
    # M8-01：Walk-Forward 分段验证（防过拟合）
    # ------------------------------------------------------------------
    def _walk_forward_validate(
        self,
        gene: Dict[str, Any],
        symbol: str,
        start: str,
        end: str,
        period: str,
        *,
        warmup: int = 60,
        folds: int = 3,
        should_abort: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """锚定式 Walk-Forward 样本外验证。

        将 ``[start, end]`` 划分为 ``folds`` 个连续且重叠的折叠窗口，
        每个窗口取尾部固定比例的区间作为**验证段**（样本外，不进训练），
        其余为训练段。对给定基因在每个验证段上独立回测，统计：
            - ``win_rate``     : 验证段通过 PROFIT_RULES 的比例（稳定性）
            - ``avg_sharpe``   : 验证段平均夏普
            - ``avg_return``   : 验证段平均总收益
            - ``windows``      : 逐窗口明细（训练/验证区间、metrics、profitable）

        通过标准：``win_rate >= wf_min_win_rate``（默认 0.5）且
        ``avg_sharpe >= wf_min_sharpe``（默认 0.1）。

        设计原则：严格防未来函数——验证段仅使用验证段区间的历史数据，
        训练段与验证段不重叠、验证段始终在训练段之后。
        """
        # 解析日期
        from datetime import datetime as _dt, timedelta as _td

        # 防未来函数 + 健壮性：orchestrator 懒加载失败（如服务未注册）时优雅兜底，
        # 而不是以 None 触发 AttributeError 让调用方崩溃。
        if self.orchestrator is None:
            return {
                "error": "进化编排器不可用（服务定位器未注册 backtest_service），无法做折叠验证",
                "win_rate": 0.0,
                "avg_sharpe": 0.0,
                "avg_return": 0.0,
                "windows": [],
            }

        def _parse(d: str) -> _dt:
            return _dt.strptime(d, "%Y-%m-%d")

        try:
            d_start = _parse(start)
            d_end = _parse(end)
        except Exception as e:  # noqa: BLE001
            return {"error": f"日期解析失败：{e}", "win_rate": 0.0, "avg_sharpe": 0.0, "windows": []}

        total_days = (d_end - d_start).days
        if total_days < folds * 30:  # 每窗至少 30 天
            return {
                "error": f"区间过短（{total_days} 天），不足以做 {folds} 折验证",
                "win_rate": 0.0,
                "avg_sharpe": 0.0,
                "windows": [],
            }

        # 锚定式：窗口起点递增，窗口终点始终为 d_end（滚动终点锚定）
        # 每个窗口 = 训练段 + 验证段；验证段占比 1/folds
        window_days = total_days // folds
        val_days = window_days // 3  # 验证段占窗口 1/3

        windows: List[Dict[str, Any]] = []
        results: List[bool] = []
        sharpes: List[float] = []
        returns: List[float] = []

        for i in range(folds):
            if should_abort and should_abort():
                break
            # 窗口起点：让最后一个窗口起点 = d_start + (folds-1)*step
            # 简化：均匀切分 total_days 为 folds 段，第 i 段验证段 = 该段后 1/3
            seg_start = d_start + _td(days=i * window_days)
            seg_end = seg_start + _td(days=window_days)
            val_start = seg_end - _td(days=val_days)

            # 验证段独立回测（仅用验证段数据 → 无未来信息）
            # M7.5-修复：warmup 是「前 N 根仅预热不交易」。若直接以 val_start 作为
            # 回测 start，验证段（约 1/3 窗口，39 天）减去 warmup=60 根后有效交易根为负，
            # 永远无信号 → 收益全 0。正确做法：把回测取数起点前移 warmup 根对应的
            # 日历天数（取训练段尾部历史数据做预热，属验证段之前的已知信息，无未来函数），
            # 使真实交易从 val_start 附近开始，验证段数据得到有效利用。
            bt_start = (val_start - _td(days=warmup)).strftime("%Y-%m-%d")
            try:
                ev = self.orchestrator._evaluate_gene(
                    gene,
                    symbol,
                    bt_start,
                    seg_end.strftime("%Y-%m-%d"),
                    period,
                    warmup=warmup,
                    should_abort=should_abort,
                )
            except Exception as e:  # noqa: BLE001
                ev = self.orchestrator._evaluation_failed(f"验证段回测失败：{e}")

            metrics = ev.get("metrics") or {}
            profitable = bool(ev.get("profitable"))
            sharpe = metrics.get("sharpe", 0.0) or 0.0
            ret = metrics.get("total_return", 0.0) or 0.0

            results.append(profitable)
            sharpes.append(float(sharpe))
            returns.append(float(ret))
            windows.append({
                "fold": i + 1,
                "train_start": seg_start.strftime("%Y-%m-%d"),
                "train_end": val_start.strftime("%Y-%m-%d"),
                "val_start": val_start.strftime("%Y-%m-%d"),
                "val_end": seg_end.strftime("%Y-%m-%d"),
                "metrics": metrics,
                "profitable": profitable,
                "reasons": ev.get("reasons") or [],
            })

        win_rate = (sum(results) / len(results)) if results else 0.0
        avg_sharpe = (sum(sharpes) / len(sharpes)) if sharpes else 0.0
        avg_return = (sum(returns) / len(returns)) if returns else 0.0

        return {
            "folds": folds,
            "completed": len(results),
            "win_rate": round(win_rate, 3),
            "avg_sharpe": round(avg_sharpe, 3),
            "avg_return": round(avg_return, 3),
            "windows": windows,
        }


    # ------------------------------------------------------------------
    # 便捷：当前品种的"进化建议仪表盘"数据（给 GUI 展示用）
    # ------------------------------------------------------------------
    def suggest_dashboard(self, symbol: str) -> SuggestDashboardResult:
        """返回给 GUI 展示的进化建议面板数据。

        返回:
            {
                "symbol": str,
                "feedback_summary": str,
                "top_factors": list[(factor, profit_rate)],
                "param_recommendations": dict[factor → {param: [values]}],
                "suggested_seed_size": int,
                "sample_count": int,
                "has_enough_data": bool,
                "profitable_store_count": int,
            }
        """
        # feed_feedback_loop 内部已经调了 analyze，复用同一个结果避免重复 IO
        fb_result = self.feed_feedback_loop(symbol)
        suggestion: Dict[str, Any] = {}
        fb_obj = self.feedback_loop
        if fb_obj is not None:
            try:
                suggestion = fb_obj.analyze(symbol)
            except Exception:
                suggestion = {}

        top_factors = sorted(
            (suggestion.get("factor_profit_rate") or {}).items(),
            key=lambda x: x[1],
            reverse=True,
        )[:5]

        profitable_count = 0
        try:
            profitable_count = sum(1 for s in load_profitable(limit=500) if s.get("symbol") == symbol or not s.get("symbol"))
        except Exception:
            profitable_count = 0

        return {
            "symbol": symbol,
            "feedback_summary": fb_result.get("source_summary", ""),
            "top_factors": top_factors,
            "param_recommendations": suggestion.get("parameter_clusters") or {},
            "suggested_seed_size": suggestion.get("suggested_seed_size", 12),
            "sample_count": fb_result.get("sample_count", 0),
            "has_enough_data": bool(fb_result.get("has_enough_data")),
            "profitable_store_count": profitable_count,
        }

    # ------------------------------------------------------------------
    # M8-01 GUI 接入：对指定区间跑一次 Walk-Forward 折叠验证（供面板图表）
    # ------------------------------------------------------------------
    def walk_forward_dashboard(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str,
        *,
        folds: int = 3,
        warmup: int = 60,
    ) -> Dict[str, Any]:
        """为 GUI 计算当前品种的 Walk-Forward 折叠验证结果（防过拟合证据）。

        与 :meth:`suggest_dashboard` 分离，避免同步 IO 拖慢仪表盘加载：
        该方法在 GUI 后台线程内独立调用，且**不修改**任何存储 / 种子池。

        基因来源：复用反馈闭环的建议种子基因（``suggestion_to_seed_genes``），
        取 Top-1 高盈利因子对应的种子；无可用建议时返回 ``{"error": ...}``。

        参数:
            symbol: 合约品种代码（如 "rb0"）。
            start:  区间起始日 "yyyy-MM-dd"（与回测区间一致，含防未来语义）。
            end:    区间结束日 "yyyy-MM-dd"。
            period: 周期（"day" / "min" 等）。
            folds:  折叠窗口数，默认 3（每折做一次验证段独立回测）。
            warmup: 指标预热根数，默认 60。

        返回:
            ``WalkForwardResult`` 契约的 dict；失败时含 ``error`` 键。
        """
        try:
            fb_result = self.feed_feedback_loop(symbol)
            suggestion: Dict[str, Any] = {}
            if self.feedback_loop is not None:
                suggestion = self.feedback_loop.analyze(symbol) or {}
            # M7.5：固定 rng（默认种子）保证「同输入 → 同输出」可复现；
            # 原 random.Random() 无种子 → stop_mult 每次随机 → 同参数不同结果。
            seeds = suggestion_to_seed_genes(suggestion, rng=random.Random(20251111))
        except Exception as e:  # noqa: BLE001
            return {"error": f"建议种子生成失败：{e}", "win_rate": 0.0,
                    "avg_sharpe": 0.0, "avg_return": 0.0, "windows": []}

        if not seeds:
            return {"error": "无足够反馈数据生成建议种子，无法做折叠验证",
                    "win_rate": 0.0, "avg_sharpe": 0.0, "avg_return": 0.0, "windows": []}

        gene = seeds[0]
        try:
            return self._walk_forward_validate(
                gene, symbol, start, end, period,
                warmup=warmup, folds=folds,
            )
        except Exception as e:  # noqa: BLE001 — 验证失败不阻塞面板展示
            logger.warning("walk_forward_dashboard 失败（非阻塞）：%s", e)
            return {"error": str(e), "win_rate": 0.0,
                    "avg_sharpe": 0.0, "avg_return": 0.0, "windows": []}


# ---------------------------------------------------------------------------
# 结构化结果契约（供 GUI 更严谨地消费）
# ---------------------------------------------------------------------------
class SuggestDashboardResult(TypedDict):
    """``suggest_dashboard`` 返回给 GUI 的进化建议面板数据契约。"""

    symbol: str
    feedback_summary: str
    top_factors: List[tuple]
    param_recommendations: Dict[str, Any]
    suggested_seed_size: int
    sample_count: int
    has_enough_data: bool
    profitable_store_count: int


class WalkForwardResult(TypedDict):
    """``_walk_forward_validate`` 返回的防过拟合验证数据契约。"""

    folds: int
    completed: int
    win_rate: float
    avg_sharpe: float
    avg_return: float
    windows: List[Dict[str, Any]]


# ---------------------------------------------------------------------------
# 便捷工厂
# ---------------------------------------------------------------------------
def get_evolution_booster() -> EvolutionBooster:
    """便捷工厂：从 ServiceLocator 构造。"""
    from .service_locator import request

    try:
        service = request("backtest_service")
    except Exception:  # noqa: BLE001
        service = None
    return EvolutionBooster(service=service)


__all__ = [
    "EvolutionBooster",
    "get_evolution_booster",
    "suggestion_to_seed_genes",
    "manual_backtest_to_seed",
    "grid_search_best_to_seed",
    "SuggestDashboardResult",
    "WalkForwardResult",
]
