"""回测执行器：把 `BacktestConfig` 快照还原成一次回测，并附加可追溯信息。

为什么要独立成模块：
    服务层、参数扫描、复跑脚本都走同一条执行路径，避免出现「手动回测」与
    「扫描/复跑」两套数值口径。执行器只做三件事：
        1) 按快照重建 Config / 合约 / 策略；
        2) 调用既有 `Backtester.run`（数值逻辑零改动）；
        3) 记录 run_id、数据指纹、成交/曲线摘要、代码版本。
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, Optional, Tuple

from .run_config import BacktestConfig
from .trace import (
    code_version,
    equity_digest,
    make_run_id,
    result_hash,
    trades_digest,
)


class ReplayMismatch(RuntimeError):
    """复跑校验不一致（数据、参数或代码已变化）。"""


def resolve_roll_schedule(cfg: BacktestConfig, feed: Any) -> Tuple[Any, Dict[str, Any]]:
    """真实主力换月调度（仅日线；失败显式报错，绝不静默退回自然月近似）。"""
    if not cfg.enable_dominant_roll:
        return None, {}
    if str(cfg.period).upper() not in ("D", "1D", "DAY", "DAILY"):
        raise ValueError(
            "真实主力换月调度仅支持日线周期（period='D'），"
            f"当前为 {cfg.period}；不支持的周期不做近似替代"
        )
    from ..data.dominant_chain import DominantChainError, build_roll_schedule

    product = cfg.symbol.split(".")[0]
    try:
        return build_roll_schedule(feed, product, cfg.start, cfg.end)
    except DominantChainError as exc:
        raise DominantChainError(f"{cfg.symbol} 真实主力换月不可用：{exc}") from exc


def build_strategy(cfg: BacktestConfig) -> Any:
    """按策略名 + 参数构造策略实例（gene 走 GeneStrategy 专门入口）。"""
    if cfg.strategy_name == "gene":
        from ..strategy.auto_evolve import GeneStrategy

        gene = (cfg.strategy_params or {}).get("gene") or cfg.strategy_params
        return GeneStrategy(cfg.symbol, dict(gene))
    from ..strategy import get_strategy_class

    cls = get_strategy_class(cfg.strategy_name)
    return cls(symbol=cfg.symbol, params=dict(cfg.strategy_params or {}))


def execute(
    cfg: BacktestConfig,
    feed: Any,
    *,
    should_abort: Optional[Callable[[], bool]] = None,
    strategy: Any = None,
    report: Optional[Tuple[str, str]] = None,
    db: Any = None,
) -> Dict[str, Any]:
    """执行一次回测并返回「结果 + 追溯元数据」。

    参数:
        cfg: 完整参数快照
        feed: 行情源（与 UI 使用的同一个 feed 即可）
        strategy: 已实例化的策略；None 时按 `cfg.strategy_name` 重建
        report: (outdir, prefix)；传入时生成既有 HTML/CSV 报告
        db: 可选的行情/引擎数据库句柄（透传给 Backtester）
    """
    from ..data.contract_specs import build_contract
    from .backtester import Backtester

    settings = cfg.to_settings()
    strategy_obj = strategy if strategy is not None else build_strategy(cfg)
    # 「不允许隐式默认值」：把策略实例的**生效参数**（含类默认值）写回快照，
    # 这样参数面板只传 {fast: 10} 时，快照里仍能看到 slow/atr_period/lots 等
    # 实际生效值；gene 策略除外（其参数即基因本身，不做二次展开）。
    effective_cfg = cfg
    if cfg.strategy_name != "gene":
        eff_params = getattr(strategy_obj, "params", None)
        if isinstance(eff_params, dict) and dict(eff_params):
            effective_cfg = cfg.with_overrides(strategy_params=dict(eff_params))
    contract = build_contract(cfg.symbol)
    roll_schedule, roll_meta = resolve_roll_schedule(effective_cfg, feed)

    bt = Backtester(settings, feed, db=db)
    bt.add_contract(contract)
    bt.add_strategy(strategy_obj)

    t0 = time.perf_counter()
    res = bt.run(
        cfg.symbol,
        cfg.start,
        cfg.end,
        cfg.period,
        cfg.warmup,
        should_abort=should_abort,
        roll_schedule=roll_schedule,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0

    report_path = None
    if report:
        outdir, prefix = report
        paths = bt.export(outdir, prefix=prefix)
        report_path = paths.get("html")

    metrics = dict(res.get("metrics") or {})
    params_hash = effective_cfg.params_hash()
    data_fp = str(res.get("data_fingerprint") or "")
    t_digest = trades_digest(res.get("trades"))
    e_digest = equity_digest(res.get("equity_curve"))
    ver = code_version()
    run_id = make_run_id(params_hash, data_fp, ver)
    r_hash = result_hash(metrics, t_digest, e_digest, data_fp, params_hash)

    out = dict(res)
    out.update(
        {
            # ---- 追溯字段（第 3 期）----
            "run_id": run_id,
            "params_json": effective_cfg.params_json(),
            "params_hash": params_hash,
            "params_snapshot": effective_cfg.params_snapshot(),
            "seed": effective_cfg.seed,
            "data_fingerprint": data_fp,
            "data_fingerprint_short": res.get("data_fingerprint_short"),
            "data_rows": res.get("data_rows"),
            "data_first": res.get("data_first"),
            "data_last": res.get("data_last"),
            "trades_digest": t_digest,
            "equity_digest": e_digest,
            "result_hash": r_hash,
            "code_version": ver.get("commit"),
            "code_dirty": ver.get("dirty"),
            "package_version": ver.get("package_version"),
            "duration_ms": round(duration_ms, 3),
            # ---- 报告与换月 ----
            "report": report_path,
            "roll_mode": "dominant" if cfg.enable_dominant_roll else "monthly_approx",
            "roll_schedule_stats": roll_meta,
        }
    )
    return out


def record_from_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """把执行结果裁剪成落库记录（不包含完整成交/曲线，避免库膨胀）。"""
    return {
        "run_id": result.get("run_id"),
        "symbol": (result.get("params_snapshot") or {}).get("data", {}).get("symbol")
        or result.get("symbol"),
        "start": (result.get("params_snapshot") or {}).get("data", {}).get("start"),
        "end": (result.get("params_snapshot") or {}).get("data", {}).get("end"),
        "period": (result.get("params_snapshot") or {}).get("data", {}).get("period"),
        "strategy_name": (result.get("params_snapshot") or {}).get("strategy", {}).get("name"),
        "seed": result.get("seed"),
        "params_hash": result.get("params_hash"),
        "params_json": result.get("params_json"),
        "data_fingerprint": result.get("data_fingerprint"),
        "data_rows": result.get("data_rows"),
        "data_first": result.get("data_first"),
        "data_last": result.get("data_last"),
        "data_source": result.get("data_source"),
        "is_synthetic": bool(result.get("is_synthetic")),
        "is_stale": bool(result.get("is_stale")),
        "as_of": str(result.get("as_of"))[:19] if result.get("as_of") else None,
        "code_version": result.get("code_version"),
        "metrics": result.get("metrics") or {},
        "trades_digest": result.get("trades_digest"),
        "equity_digest": result.get("equity_digest"),
        "result_hash": result.get("result_hash"),
        "duration_ms": result.get("duration_ms"),
        "note": result.get("data_note") or "",
    }


def replay_run(
    store: Any, run_id: str, feed: Any, cfg_override: Optional[BacktestConfig] = None
) -> Dict[str, Any]:
    """按 run_id 复跑并逐项校验一致性。

    校验项：
        - 参数快照哈希：当前重建配置与落库 params_json 的哈希一致；
        - 数据指纹：本次实际读取的窗口与落库指纹一致（不一致直接判失败，
          因为「数据变了」时结果必然不同，不能假装通过）；
        - run_id / result_hash / trades_digest / metrics 逐项比对。

    返回:
        {"ok": bool, "checks": [...], "result": 本次结果}
    """
    rec = store.get_run(run_id)
    if rec is None:
        raise KeyError(f"backtest_runs 中不存在 run_id={run_id}")
    snap = rec.get("params") or json.loads(rec["params_json"])
    cfg = cfg_override or BacktestConfig.from_snapshot(snap)
    result = execute(cfg, feed)

    checks = []

    def _check(name: str, expected: Any, actual: Any) -> None:
        ok = expected == actual
        checks.append({"name": name, "expected": expected, "actual": actual, "ok": ok})

    _check("params_hash", rec.get("params_hash"), cfg.params_hash())
    _check("data_fingerprint", rec.get("data_fingerprint"), result.get("data_fingerprint"))
    _check("run_id", rec.get("run_id"), result.get("run_id"))
    _check("result_hash", rec.get("result_hash"), result.get("result_hash"))
    _check("trades_digest", rec.get("trades_digest"), result.get("trades_digest"))
    _check("equity_digest", rec.get("equity_digest"), result.get("equity_digest"))
    stored_metrics = rec.get("metrics") or {}
    # 指标里可能存在 NaN，直接用 == 会因 NaN != NaN 误报，改用规范化 JSON 比对
    _check(
        "metrics",
        json.dumps(stored_metrics, sort_keys=True, default=str),
        json.dumps(result.get("metrics") or {}, sort_keys=True, default=str),
    )
    ok = all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks, "result": result}


__all__ = [
    "execute",
    "build_strategy",
    "resolve_roll_schedule",
    "record_from_result",
    "replay_run",
    "ReplayMismatch",
]
