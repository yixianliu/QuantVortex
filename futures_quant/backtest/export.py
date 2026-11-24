"""回测结果导出（CSV + JSON），供 UI 后续接「导出」按钮。

导出内容严格对应任务要求：
    - KPI（含参数快照与数据指纹）；
    - 成交明细；
    - 资金曲线；
    - 一份完整 JSON（参数快照 + 追溯字段 + KPI + 成交）。
"""

from __future__ import annotations

import csv
import json
import os
from typing import Any, Dict, Optional

_TRACE_KEYS = (
    "run_id",
    "data_fingerprint",
    "data_rows",
    "data_first",
    "data_last",
    "seed",
    "data_source",
    "is_synthetic",
    "is_stale",
    "as_of",
    "code_version",
    "code_dirty",
    "package_version",
    "params_hash",
    "trades_digest",
    "equity_digest",
    "result_hash",
    "duration_ms",
)


def _trade_row(t: Any) -> Dict[str, Any]:
    if isinstance(t, dict):
        return dict(t)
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


def export_result(
    result: Dict[str, Any], outdir: str, prefix: Optional[str] = None
) -> Dict[str, str]:
    """导出一次回测结果，返回各文件路径。

    参数:
        result: runner.execute() 的返回值
        outdir: 输出目录
        prefix: 文件名前缀；默认使用 run_id（保证多次导出不互相覆盖）
    """
    os.makedirs(outdir, exist_ok=True)
    prefix = prefix or str(result.get("run_id") or "backtest")

    kpi_path = os.path.join(outdir, f"{prefix}_kpi.csv")
    trades_path = os.path.join(outdir, f"{prefix}_trades.csv")
    equity_path = os.path.join(outdir, f"{prefix}_equity.csv")
    json_path = os.path.join(outdir, f"{prefix}_run.json")

    # ---- KPI + 追溯字段（CSV 纵向排列，便于肉眼核对）----
    metrics = dict(result.get("metrics") or {})
    rows = [("metric", "value")]
    rows.extend((str(k), v) for k, v in metrics.items())
    rows.extend((k, result.get(k)) for k in _TRACE_KEYS)
    with open(kpi_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerows(rows)

    # ---- 成交明细 ----
    trades = [_trade_row(t) for t in result.get("trades") or []]
    fieldnames = [
        "datetime",
        "symbol",
        "direction",
        "offset",
        "quantity",
        "price",
        "commission",
        "pnl",
        "multiplier",
    ]
    with open(trades_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(trades)

    # ---- 资金曲线 ----
    with open(equity_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["datetime", "equity", "available"])
        for p in result.get("equity_curve") or []:
            writer.writerow([str(p[0]), float(p[1]), float(p[2])])

    # ---- 完整 JSON（参数快照 + 追溯 + KPI + 成交）----
    payload = {
        "run_id": result.get("run_id"),
        "params_snapshot": result.get("params_snapshot"),
        "params_json": result.get("params_json"),
        "metrics": metrics,
        "trace": {k: result.get(k) for k in _TRACE_KEYS},
        "roll_mode": result.get("roll_mode"),
        "roll_schedule_stats": result.get("roll_schedule_stats"),
        "roll_events": result.get("roll_events"),
        "roll_cost_basis": result.get("roll_cost_basis"),
        "total_roll_cost": result.get("total_roll_cost"),
        "trades": trades,
    }
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)

    return {"kpi": kpi_path, "trades": trades_path, "equity": equity_path, "json": json_path}


def export_stored_run(store: Any, run_id: str, outdir: str) -> Dict[str, str]:
    """导出已落库的 run 元数据（KPI + 参数快照 + 指纹）。

    注意：库中只保存摘要与指纹，不保存逐笔成交/完整曲线（这是规模化设计
    的一部分）。需要完整明细时，先用 `scripts/replay_run.py` 按 run_id 复跑，
    再调用 `export_result()`。
    """
    rec = store.get_run(run_id)
    if rec is None:
        raise KeyError(f"backtest_runs 中不存在 run_id={run_id}")
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{run_id}_stored.json")
    payload = {
        k: rec.get(k)
        for k in (
            "run_id",
            "params_hash",
            "data_fingerprint",
            "data_rows",
            "data_first",
            "data_last",
            "seed",
            "data_source",
            "is_synthetic",
            "is_stale",
            "as_of",
            "code_version",
            "trades_digest",
            "equity_digest",
            "result_hash",
            "duration_ms",
            "created_at",
            "attempts",
            "note",
        )
    }
    payload["params_snapshot"] = rec.get("params")
    payload["metrics"] = rec.get("metrics")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
    return {"json": path}


__all__ = ["export_result", "export_stored_run"]
