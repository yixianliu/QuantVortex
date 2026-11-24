"""参数网格扫描（边算边汇总，峰值内存与「组合数」解耦）。

背景：
    第 7 期实测单次回测内存 0.77MB / 峰值 1.7MB，参数扫描 0.18MB/组合。
    若把每个组合的完整成交与资金曲线都留在内存里，1000 组合就要 180MB+，
    且随组合数线性增长——这是「规模化」的真正瓶颈，而不是撮合算力。

本模块的做法：
    - 每个组合跑完立刻压成「KPI + 曲线摘要 + 摘要哈希」，随后释放完整结果；
    - 摘要按条数/字节双阈值封顶，超限即落盘到 JSONL（或直接丢弃并计数）；
    - 仅保留 Top-K 组合的完整明细（默认 5 个），需要更多明细时按需重跑；
    - 多品种 × 多参数组合统一走同一执行器 `runner.execute`，数值口径不变。

可配置上限（`SweepLimits`）：
    max_summaries_in_memory：内存中最多保留多少条组合摘要；
    memory_budget_mb：摘要占用字节上限（与条数上限同时生效，先到先触发）；
    top_k：保留完整明细的条数（0 表示不保留明细）；
    summary_sink：摘要落盘路径（JSONL）；None 时超限摘要直接丢弃并计数。
"""

from __future__ import annotations

import heapq
import itertools
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .run_config import BacktestConfig
from .runner import execute

_MB = 1024 * 1024

# 组合摘要中保留的 KPI 字段（其余指标仍在 metrics 里全量保留）
_KPI_KEYS = (
    "start_equity",
    "end_equity",
    "total_return",
    "annual_return",
    "sharpe",
    "max_drawdown",
    "win_rate",
    "profit_factor",
    "num_fills",
    "num_closing_trades",
    "var_95",
    "max_consecutive_loss",
)


@dataclass
class SweepLimits:
    """扫描内存/明细保留策略。"""

    max_summaries_in_memory: int = 5000
    memory_budget_mb: float = 256.0
    top_k: int = 5
    batch_size: int = 50
    summary_sink: Optional[str] = None

    def budget_bytes(self) -> int:
        return max(1, int(self.memory_budget_mb * _MB))

    def validate(self) -> None:
        if self.max_summaries_in_memory < 1:
            raise ValueError("max_summaries_in_memory 必须 >= 1")
        if self.memory_budget_mb <= 0:
            raise ValueError("memory_budget_mb 必须 > 0")
        if self.top_k < 0:
            raise ValueError("top_k 必须 >= 0")
        if self.batch_size < 1:
            raise ValueError("batch_size 必须 >= 1")


def expand_grid(
    grid: Mapping[str, Sequence[Any]], fixed: Optional[Mapping[str, Any]] = None
) -> List[Dict[str, Any]]:
    """展开参数网格（键排序 + 列表顺序固定，保证每次组合顺序一致）。

    例: {"fast": [5, 10], "slow": [30, 60]} -> 4 个组合，顺序固定。
    """
    keys = sorted(k for k in grid.keys())
    lists = [list(grid[k]) for k in keys]
    out: List[Dict[str, Any]] = []
    for values in itertools.product(*lists):
        combo = dict(zip(keys, values))
        if fixed:
            combo.update(dict(fixed))
        out.append(combo)
    return out


def _curve_summary(curve: Iterable[Any]) -> Dict[str, Any]:
    """资金曲线摘要：点数、首末时间、起止/最低/最高权益（不保留逐点数据）。"""
    points = list(curve or [])
    if not points:
        return {
            "points": 0,
            "first": None,
            "last": None,
            "start": None,
            "end": None,
            "min": None,
            "max": None,
        }
    eqs = [float(p[1]) for p in points]
    return {
        "points": len(points),
        "first": str(points[0][0]),
        "last": str(points[-1][0]),
        "start": round(eqs[0], 2),
        "end": round(eqs[-1], 2),
        "min": round(min(eqs), 2),
        "max": round(max(eqs), 2),
    }


def _score(metrics: Mapping[str, Any]) -> tuple:
    """组合排序键：无夏普时视为最差；同夏普按总收益。"""
    sharpe = metrics.get("sharpe")
    s = float(sharpe) if sharpe is not None else float("-inf")
    ret = metrics.get("total_return")
    r = float(ret) if ret is not None else float("-inf")
    return (s, r)


def _summarize(
    result: Dict[str, Any], symbol: str, combo: Dict[str, Any], combo_index: int
) -> Dict[str, Any]:
    metrics = dict(result.get("metrics") or {})
    # 记录「生效参数」（runner 已把策略默认值展开进快照），保证摘要可追溯
    eff_params = ((result.get("params_snapshot") or {}).get("strategy") or {}).get("params")
    return {
        "combo_index": combo_index,
        "symbol": symbol,
        "params": dict(eff_params or combo),
        "kpi": {k: metrics.get(k) for k in _KPI_KEYS},
        "metrics": metrics,
        "curve_summary": _curve_summary(result.get("equity_curve")),
        "run_id": result.get("run_id"),
        "data_fingerprint": result.get("data_fingerprint"),
        "trades_digest": result.get("trades_digest"),
        "equity_digest": result.get("equity_digest"),
        "result_hash": result.get("result_hash"),
        "duration_ms": result.get("duration_ms"),
    }


def _serializable_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """把执行结果转成可 JSON 落盘的形态（成交对象转 dict）。"""

    def _trade(t: Any) -> Dict[str, Any]:
        if isinstance(t, dict):
            return t
        return {
            "datetime": str(getattr(t, "datetime", "")),
            "symbol": getattr(t, "symbol", ""),
            "direction": getattr(getattr(t, "direction", ""), "value", ""),
            "offset": getattr(getattr(t, "offset", ""), "value", ""),
            "quantity": int(getattr(t, "quantity", 0)),
            "price": float(getattr(t, "price", 0.0)),
            "commission": float(getattr(t, "commission", 0.0)),
            "pnl": float(getattr(t, "pnl", 0.0)),
            "multiplier": float(getattr(t, "multiplier", 1.0)),
        }

    out = {
        k: v for k, v in result.items() if k not in ("trades", "equity_curve", "params_snapshot")
    }
    out["trades"] = [_trade(t) for t in result.get("trades") or []]
    out["equity_curve"] = [
        [str(p[0]), float(p[1]), float(p[2])] for p in result.get("equity_curve") or []
    ]
    out["params_snapshot"] = result.get("params_snapshot")
    return out


def run_sweep(
    feed: Any,
    base_config: BacktestConfig,
    grid: Mapping[str, Sequence[Any]] | Sequence[Mapping[str, Any]],
    *,
    symbols: Optional[Sequence[str]] = None,
    fixed_params: Optional[Mapping[str, Any]] = None,
    limits: Optional[SweepLimits] = None,
    should_abort: Optional[Any] = None,
    on_progress: Optional[Any] = None,
    detail_sink: Optional[str] = None,
) -> Dict[str, Any]:
    """执行「品种 × 参数组合」扫描，返回紧凑汇总报告。

    参数:
        feed: 行情源
        base_config: 基础快照（symbol/start/end/period 等）
        grid: 参数字典 {参数名: 候选值列表}，或已展开的组合列表
        symbols: 多品种列表；None 时仅用 base_config.symbol
        fixed_params: 对每个组合都生效的固定参数
        limits: 内存/明细策略
        should_abort: 协作式中断谓词（透传内核）
        on_progress: 回调 (已完成数, 总数, 最新摘要)
        detail_sink: 每个组合的完整明细落盘路径（JSONL，按需开启）

    返回:
        {
          "run_count", "combo_count", "symbols", "elapsed_ms",
          "summaries"（内存中保留的摘要）, "retained", "spooled", "dropped",
          "summary_bytes_peak", "top"（Top-K 完整明细）, "aggregate",
          "limits", "spool_path"
        }
    """
    limits = limits or SweepLimits()
    limits.validate()
    symbols = list(symbols) if symbols else [base_config.symbol]
    if isinstance(grid, Mapping):
        combos = expand_grid(grid, fixed_params)
    else:
        combos = [dict(c, **(fixed_params or {})) for c in grid]

    total = len(symbols) * len(combos)
    summaries: List[Dict[str, Any]] = []
    summary_bytes = 0
    peak_summary_bytes = 0
    spooled = dropped = 0
    top_heap: List[tuple] = []  # 最小堆：[(score..., seq, detail)]
    seq = 0
    # 全量聚合（不依赖内存中保留的摘要，落盘/丢弃后仍然准确）
    best_all: Optional[Dict[str, Any]] = None
    worst_all: Optional[Dict[str, Any]] = None
    sharpe_sum = 0.0
    sharpe_n = 0
    engine_ms_total = 0.0
    t0 = time.perf_counter()

    spool_fh = None
    detail_fh = None
    if limits.summary_sink:
        os.makedirs(os.path.dirname(os.path.abspath(limits.summary_sink)), exist_ok=True)
        spool_fh = open(limits.summary_sink, "w", encoding="utf-8")
    if detail_sink:
        os.makedirs(os.path.dirname(os.path.abspath(detail_sink)), exist_ok=True)
        detail_fh = open(detail_sink, "w", encoding="utf-8")

    def _spill_one() -> None:
        """把最早的摘要移出内存：有 sink 就落盘，否则计数丢弃。"""
        nonlocal spooled, dropped, summary_bytes
        if not summaries:
            return
        item = summaries.pop(0)
        size = _size_of(item)
        summary_bytes -= size
        if spool_fh is not None:
            spool_fh.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
            spooled += 1
        else:
            dropped += 1

    done = 0
    try:
        for symbol in symbols:
            for ci, combo in enumerate(combos):
                cfg = base_config.with_overrides(symbol=symbol, strategy_params=combo)
                result = execute(cfg, feed, should_abort=should_abort)
                summary = _summarize(result, symbol, combo, ci)
                done += 1

                if detail_fh is not None:
                    detail_fh.write(
                        json.dumps(_serializable_result(result), ensure_ascii=False, default=str)
                        + "\n"
                    )

                summaries.append(summary)
                size = _size_of(summary)
                summary_bytes += size
                peak_summary_bytes = max(peak_summary_bytes, summary_bytes)
                # 全量聚合（即使摘要随后被落盘/丢弃，best/worst 仍然真实）
                score = _score(summary["metrics"])
                if best_all is None or score > _score(best_all["metrics"]):
                    best_all = summary
                if worst_all is None or score < _score(worst_all["metrics"]):
                    worst_all = summary
                sharpe = summary["metrics"].get("sharpe")
                if sharpe is not None:
                    sharpe_sum += float(sharpe)
                    sharpe_n += 1
                engine_ms_total += float(summary.get("duration_ms") or 0.0)

                # Top-K 完整明细（只保留有限条，避免内存随组合数增长）
                if limits.top_k > 0:
                    seq += 1
                    entry = (
                        _score(summary["metrics"]),
                        seq,
                        {
                            "symbol": symbol,
                            "params": dict(combo),
                            "metrics": summary["metrics"],
                            "run_id": summary["run_id"],
                            "result_hash": summary["result_hash"],
                            "trades_digest": summary["trades_digest"],
                            "equity_curve": result.get("equity_curve") or [],
                            "trades": result.get("trades") or [],
                        },
                    )
                    heapq.heappush(top_heap, entry)
                    if len(top_heap) > limits.top_k:
                        heapq.heappop(top_heap)

                # 双阈值封顶：条数或字节先到即触发；每批最多清理 batch_size 条
                while (
                    len(summaries) > limits.max_summaries_in_memory
                    or summary_bytes > limits.budget_bytes()
                ):
                    before = len(summaries)
                    _spill_one()
                    if len(summaries) >= before:  # 防御：无可清理时退出
                        break
                del result

                if on_progress is not None:
                    on_progress(done, total, summary)
    finally:
        if spool_fh is not None:
            spool_fh.close()
        if detail_fh is not None:
            detail_fh.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    top = [e[2] for e in sorted(top_heap, key=lambda x: x[0], reverse=True)]

    return {
        "run_count": done,
        "combo_count": len(combos),
        "symbols": symbols,
        "elapsed_ms": round(elapsed_ms, 2),
        "engine_ms_total": round(engine_ms_total, 2),
        "summaries": summaries,
        "retained": len(summaries),
        "spooled": spooled,
        "dropped": dropped,
        "summary_bytes_peak": peak_summary_bytes,
        "top": top,
        "aggregate": {
            "best": best_all,
            "worst": worst_all,
            "mean_sharpe": (round(sharpe_sum / sharpe_n, 3) if sharpe_n else None),
        },
        "limits": {
            "max_summaries_in_memory": limits.max_summaries_in_memory,
            "memory_budget_mb": limits.memory_budget_mb,
            "top_k": limits.top_k,
            "batch_size": limits.batch_size,
        },
        "spool_path": limits.summary_sink,
    }


def _size_of(obj: Any) -> int:
    """摘要的内存占用估算（JSON 字符数，中文按 UTF-8 字节计）。"""
    try:
        return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


__all__ = ["SweepLimits", "expand_grid", "run_sweep"]
