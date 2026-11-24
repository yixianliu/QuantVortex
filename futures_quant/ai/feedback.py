"""预测学习反馈模块（自动学习闭环）。

职责：
    1. 结算：把「未结算」的预测记录与后续真实行情比对，判定方向是否命中，
       写回 store（actual_return_pct / score(命中标记) / closed_ts）。
    2. 统计：按 总体 / 模型 / 行情状态 / 配置 聚合方向命中率，供看板展示。
    3. 自适应：基于历史命中率，为某行情状态挑选经验最优的模型配置
       （extended_features / use_ensemble），并据历史校准「置信度」。
       默认回退「增强模型」以保证可用性（与「运行预测」一键式设计一致），
       仅当该行情状态双侧配置均积累到足够样本时才启用自适应切换。

所有「实际收益」均为近似：以预测时 last_close 为起点，与当前
向前 horizon 根 K 线的收盘比。合成/实盘源下仅作反馈信号，非精确回测。
"""

from __future__ import annotations

import datetime as dt
import math

import numpy as np

from ..indicators.tech import add_indicators

# M3-11：阈值集中化（默认值 == 改造前字面量，行为不变）
from .constants import FEEDBACK as _FC


def quick_regime(df) -> str:
    """在不训练模型的前提下，用 ADX + 均线排列快速判断行情状态。"""
    try:
        ind = add_indicators(df)
        last = ind.iloc[-1]
        adx = float(last["ADX"]) if "ADX" in ind else 0.0
        close = ind["close"].astype(float)
        ma5 = float(close.tail(_FC.regime_ma_fast).mean())
        ma20 = float(close.tail(_FC.regime_ma_slow).mean())
        if (
            adx > _FC.trend_adx_threshold
            and ma20
            and abs(ma5 - ma20) / ma20 > _FC.trend_ma_divergence
        ):
            return "趋势行情"
    except Exception:
        pass
    return "震荡行情"


def evaluate_prediction(store, row: dict, mdm) -> dict | None:
    """结算单条未预测记录，返回 {hit, actual_return_pct, y_up} 或 None（样本不足跳过）。

    y_up = 1 表示 horizon 内实际上涨（close 比预测时 last_close 高），
    是校准系统的「标签」（label），供 reliability_calibration 与
    analysis_store.prediction_stats 统一使用。
    """
    sym = row.get("symbol")
    per = row.get("period") or "D"
    horizon = int(row.get("horizon") or _FC.default_horizon)
    last_close = float(row.get("last_close") or 0.0)
    if not sym or last_close <= 0:
        return None
    try:
        # 取 horizon+eval_bar_buffer 根 bars：horizon 根用于结算，其余作安全缓冲
        df = mdm.get_bars(sym, per, limit=horizon + _FC.eval_bar_buffer)
    except Exception:
        return None
    if df is None or len(df) < _FC.min_eval_bars:
        return None
    # 预测时的 last_close 是最后一条 bar 的 close，实际结果是最后一条 bar 的 close
    actual = float(df["close"].iloc[-1]) / last_close - 1.0
    y_up = 1.0 if actual > 0.0 else 0.0
    p_up = float(row.get("p_up") or _FC.neutral_p_up)
    # 方向命中：看多(p_up>=neutral) 且实际上涨，或看空(p_up<neutral) 且实际下跌
    nu = _FC.neutral_p_up
    hit = 1 if (p_up >= nu and actual > 0) or (p_up < nu and actual < 0) else 0
    try:
        store.update_prediction_outcome(
            int(row["id"]), round(actual * 100, 3), hit, str(dt.datetime.now()), y_up
        )
    except Exception:
        return None
    return {"hit": hit, "actual_return_pct": actual * 100, "y_up": y_up}


def evaluate_all_open(store, mdm, max_n: int = None) -> dict:
    """结算所有未结算预测，返回 {evaluated, hits, total} 概要。"""
    if max_n is None:
        max_n = _FC.max_eval_rows
    open_rows = store.query_open_predictions(limit=max_n)
    evaluated = hits = 0
    for row in open_rows:
        res = evaluate_prediction(store, row, mdm)
        if res is not None:
            evaluated += 1
            hits += res["hit"]
    return {"evaluated": evaluated, "hits": hits, "rate": (hits / evaluated) if evaluated else None}


def adaptive_config(store, regime: str, min_samples: int = None) -> dict:
    """为给定行情状态挑选经验最优配置。

    仅当该行情状态下，『增强』与『基础』两种配置各自积累 >= min_samples
    条已结算样本时，才返回历史命中率更高的那一个；否则回退增强模型
    （保证一键预测始终可用、不依赖历史）。
    """
    stats = store.prediction_stats()
    by_config = stats.get("by_config", {})
    enh = by_config.get("enhanced")
    base = by_config.get("baseline")
    # 仅统计与 regime 相关的样本（prediction_stats 已按 regime 分组）
    # 【已知不一致·未改动】docstring 承诺「该行情状态下」各自积累 min_samples，
    # 但 enh/base 取自 by_config 的**全局**统计，`rg` 未参与判定。
    # M3-11 只做阈值集中化，不擅自改判定口径（属业务决策，待确认），此处保持原样。
    if min_samples is None:
        min_samples = _FC.adaptive_min_samples
    # 需要双侧都有足够样本才切换
    enh_n = enh["total"] if enh else 0
    base_n = base["total"] if base else 0
    if enh_n >= min_samples and base_n >= min_samples:
        enh_rate = enh.get("rate")
        base_rate = base.get("rate")
        if enh_rate is not None and base_rate is not None and base_rate > enh_rate:
            return {
                "extended_features": False,
                "use_ensemble": False,
                "source": "adaptive",
                "rate": round(base_rate, 3),
            }
    return {
        "extended_features": True,
        "use_ensemble": True,
        "source": "default",
        "rate": round(enh.get("rate"), 3) if enh else None,
    }


def calibrated_confidence(
    store, regime: str, config: str, base_p_up: float, min_samples: int = None
) -> float:
    """用历史命中率校准置信度：若该 (regime, config) 积累足够样本，
    返回历史方向命中率；否则回退模型自带的 p_up。
    """
    if min_samples is None:
        min_samples = _FC.confidence_min_samples
    stats = store.prediction_stats()
    by_regime = stats.get("by_regime", {})
    rg = by_regime.get(regime)
    if rg and rg.get("total", 0) >= min_samples and rg.get("rate") is not None:
        return float(rg["rate"])
    return float(base_p_up)


def _fill_none(vals):
    """前后向填充 None；若全为 None 则填 0.5。"""
    n = len(vals)
    out = list(vals)
    last = None
    for i in range(n - 1, -1, -1):
        if out[i] is not None:
            last = out[i]
        elif last is not None:
            out[i] = last
    last = None
    for i in range(n):
        if out[i] is not None:
            last = out[i]
        elif last is not None:
            out[i] = last
    return [(v if v is not None else _FC.empty_bin_prior) for v in out]


def _pava(y):
    """保序回归（非递减）：用栈合并相邻逆序块，返回长度同 y 的单调序列。"""
    n = len(y)
    stack = []  # 每项为 [加权均值, 计数, 起始索引]
    for i in range(n):
        stack.append([float(y[i]), 1.0, i])
        while len(stack) >= 2 and stack[-1][0] < stack[-2][0]:
            m1, c1, s1 = stack[-2]
            m2, c2, _ = stack[-1]
            stack[-2] = [(m1 * c1 + m2 * c2) / (c1 + c2), c1 + c2, s1]
            stack.pop()
    out = [0.0] * n
    for mean, count, start in stack:
        for k in range(start, start + int(count)):
            out[k] = mean
    return out


def _wilson(p: float, n: int, z: float = None) -> tuple:
    """二项比例 Wilson (1-α) 置信区间（小样本稳健，不截断为 0/1 奇点）。

    返回 (lo, hi)∈[0, 1]；n<=0 时退化到整段 [0, 1]。
    """
    if z is None:
        z = _FC.wilson_z_95
    if n <= 0:
        return (0.0, 1.0)
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))


def reliability_calibration(
    store, regime: str | None = None, min_samples: int = None, nbins: int = None
):
    """构建「预测概率 → 真实命中率」的可靠性校准映射（out-of-time 实证校准）。

    返回 (calib_fn, info)：
      calib_fn(p)：输入模型 p_up∈[0, 1]，输出校准后概率；样本不足返回 None。
      info：{"coverage": int, "status": str, "bins": [(center, smoothed, n)]}

    三档回退：① 该行情状态样本 ≥ min_samples → 用其分箱；
             ② 否则用全局样本；③ 仍不足 → 返回 None（调用方回退扁平 regime 命中率）。
    分箱后做保序(PAVA)平滑，保证校准映射单调非递减，抑制小样本抖动过拟合。
    这是把模型「自信度」变成「真实可信度」的闭环——喂给 predictor.calibrate_p_up。
    """
    if min_samples is None:
        min_samples = _FC.calibration_min_samples
    if nbins is None:
        nbins = _FC.calibration_bins
    rows = store.query_closed_for_calibration(limit=_FC.calibration_row_limit)

    def _pts(subset):
        """处理pts。

        参数:
            subset"""
        out = []
        for r in subset:
            p = r.get("p_up")
            y = r.get("y_up")
            if p is None or y is None:
                continue
            out.append((float(p), float(y)))
        return out

    all_pts = _pts(rows)
    if regime:
        pts = [
            (float(r["p_up"]), float(r.get("y_up") or 0.0))
            for r in rows
            if r.get("p_up") is not None
            and r.get("y_up") is not None
            and (r.get("regime") or "未知") == regime
        ]
    else:
        pts = [
            (float(r["p_up"]), float(r.get("y_up") or 0.0))
            for r in rows
            if r.get("p_up") is not None and r.get("y_up") is not None
        ]
    if len(pts) < min_samples:
        pts = all_pts  # ② 退全局
    if len(pts) < min_samples:
        return None, {"coverage": len(all_pts), "status": "insufficient"}

    edges = [i / nbins for i in range(nbins + 1)]
    centers = [(edges[i] + edges[i + 1]) / 2 for i in range(nbins)]
    bin_hits = [0] * nbins
    bin_n = [0] * nbins
    for p, h in pts:
        idx = min(nbins - 1, max(0, int(p * nbins)))
        bin_n[idx] += 1
        bin_hits[idx] += h
    emp = [(bin_hits[i] / bin_n[i] if bin_n[i] else None) for i in range(nbins)]
    emp = _fill_none(emp)
    smoothed = _pava(emp)
    # Wilson 95% 置信带：每个分箱经验命中率的区间（小样本稳健），
    # 反映该档概率校准的可信度——空分箱记 (None, None) 不画带。
    bands = []
    for i in range(nbins):
        if bin_n[i] > 0:
            bands.append(_wilson(float(bin_hits[i]) / bin_n[i], bin_n[i]))
        else:
            bands.append((None, None))

    def _calib_fn(p: float) -> float:
        return float(np.interp(float(p), centers, smoothed))

    return _calib_fn, {
        "coverage": len(pts),
        "status": "ok",
        "bins": [
            (
                round(centers[i], 2),
                round(float(smoothed[i]), 3),
                bin_n[i],
                (round(bands[i][0], 3) if bands[i][0] is not None else None),
                (round(bands[i][1], 3) if bands[i][1] is not None else None),
            )
            for i in range(nbins)
        ],
    }


def calibration_band_at(bins, p_up) -> tuple:
    """在给定 p_up 处，对分箱 (center, smoothed, n, lo, hi) 插值出校准置信区间。

    返回 (lo, hi)（已 clamp 到 [0, 1] 的连续插值）；无可用分箱返回 (None, None)。
    用于把校准不确定度直接挂到「本次预测」落点上。
    """
    pts = [
        (c, lo, hi)
        for (c, s, n, lo, hi) in (bins or [])
        if lo is not None and hi is not None and n > 0
    ]
    if not pts:
        return (None, None)
    p = float(p_up)
    cs = [t[0] for t in pts]
    los = [t[1] for t in pts]
    his = [t[2] for t in pts]
    return (float(np.interp(p, cs, los)), float(np.interp(p, cs, his)))


def mean_band_width(bins) -> float | None:
    """各分箱（n>=min_bin_samples）Wilson 区间宽度的均值，反映校准整体不确定性。"""
    vals = [
        hi - lo
        for (c, s, n, lo, hi) in (bins or [])
        if lo is not None and hi is not None and n >= _FC.min_bin_samples
    ]
    if not vals:
        return None
    return float(np.mean(vals))


def reliability_summary(store, min_samples: int = None) -> str:
    """生成可靠性校准的看板文本（样本充足时展示分档映射）。"""
    if min_samples is None:
        min_samples = _FC.calibration_min_samples
    fn, info = reliability_calibration(store, regime=None, min_samples=min_samples)
    if fn is None:
        return f"可靠性校准：样本不足（需 ≥{min_samples} 条已结算预测），" f"暂沿用扁平命中率。"
    lines = [f"可靠性校准已启用（样本 {info['coverage']} 条，out-of-time 实证）："]
    for c, s, n, *_ in info["bins"]:
        if n >= _FC.min_bin_samples:
            lines.append(f"  模型说涨 {c*100:.0f}% → 历史实际命中 {s*100:.0f}%（{n}次）")
    # 校准区间宽度：把 Wilson 置信带的不确定性也写进看板，避免只看点估计
    mbw = mean_band_width(info["bins"])
    if mbw is not None:
        if mbw > _FC.wide_band_threshold:
            lines.append(f"  校准区间宽度约 {mbw*100:.0f}pp（偏宽，单点校准仅供参考）")
        else:
            lines.append(f"  校准区间宽度约 {mbw*100:.0f}pp（区间较窄，校准较可信）")
    return "\n".join(lines)


def recommend_text(store) -> str:
    """生成「自适应建议」文本，供看板展示。"""
    stats = store.prediction_stats()
    total = stats.get("total", 0)
    rate = stats.get("rate")
    if total == 0 or rate is None:
        return "暂无已结算预测，运行若干次预测后将自动积累学习样本。"
    lines = [f"已结算预测 {total} 次，总体方向命中率 {rate*100:.0f}%。"]
    by_config = stats.get("by_config", {})
    enh = by_config.get("enhanced")
    base = by_config.get("baseline")
    if enh and base and enh.get("rate") is not None and base.get("rate") is not None:
        better = "增强模型" if enh["rate"] >= base["rate"] else "基础模型"
        lines.append(
            f"历史对比：增强模型命中率 "
            f"{(enh['rate']*100):.0f}%（{enh['total']}次） vs "
            f"基础模型 {(base['rate']*100):.0f}%（{base['total']}次），"
            f"当前倾向使用「{better}」。"
        )
    by_regime = stats.get("by_regime", {})
    if by_regime:
        best = max(by_regime.items(), key=lambda kv: (kv[1].get("rate") or 0))
        if best[1].get("rate") is not None:
            lines.append(
                f"分行情看，「{best[0]}」方向可辨性最强"
                f"（命中率 {(best[1]['rate']*100):.0f}%）。"
            )
    # 可靠性校准（样本外实证）：模型概率 → 真实命中率 的映射状态
    lines.append(reliability_summary(store))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# M7.4 用户反馈闭环：实盘/回测交易结果写回 → 触发再训练
# ---------------------------------------------------------------------------
def record_trade_feedback(
    store, trades: list, symbol: str, period: str = "D", source: str = "backtest"
) -> dict:
    """把实盘/回测交易结果写回反馈样本库，作为再训练监督信号。

    参数:
        store: 需具备 ``append_feedback_sample(dict)`` 接口（见 analysis_store）。
        trades: 交易记录列表，每条含 pnl（绝对盈亏）与可选 close。
        symbol / period: 品种与周期。
        source: 数据来源（"backtest" / "live"）。

    返回:
        ``{count, avg_pnl, win_rate, total_pnl, source, symbol}``。
    离线安全：store 缺接口时返回 count=0，不抛错。
    """
    total = 0.0
    wins = 0
    n = 0
    try:
        for t in trades or []:
            pnl = float(t.get("pnl") or 0.0)
            total += pnl
            if pnl > 0:
                wins += 1
            n += 1
            sample = {
                "ts": str(dt.datetime.now()),
                "symbol": symbol,
                "period": period,
                "source": source,
                "pnl": round(pnl, 4),
                "closed": t.get("close"),
            }
            store.append_feedback_sample(sample)
    except Exception:
        return {
            "count": 0,
            "avg_pnl": 0.0,
            "win_rate": 0.0,
            "total_pnl": 0.0,
            "source": source,
            "symbol": symbol,
        }
    return {
        "count": n,
        "avg_pnl": (total / n) if n else 0.0,
        "win_rate": (wins / n) if n else 0.0,
        "total_pnl": round(total, 4),
        "source": source,
        "symbol": symbol,
    }


def trigger_retrain(
    feedback_fn, store, symbol: str, min_samples: int = None, should_retrain=None
) -> dict:
    """满足条件时触发一次再训练（手动/反馈闭环，不定时——决策门 D7.1）。

    参数:
        feedback_fn: 再训练回调 ``fn(symbol, store) -> dict``（内部调 predictor.fit 等）。
        store: 反馈样本库。
        symbol: 品种。
        min_samples: 触发再训练所需最小反馈样本数。
        should_retrain: 可选谓词 ``(n_samples, symbol) -> bool``，覆盖默认阈值逻辑。

    返回:
        ``{triggered: bool, n_samples: int, result: dict|None, reason: str}``。
    """
    # M1-01：store 现统一提供 feedback_sample_count（见 AnalysisStore）；
    # 直接调用，缺失方法时由下方 except 兜底置 0，不再用 hasattr 静默跳过。
    if min_samples is None:
        min_samples = _FC.retrain_min_samples
    try:
        n = int(store.feedback_sample_count(symbol))
    except Exception:
        n = 0
    if should_retrain is not None:
        do = bool(should_retrain(n, symbol))
    else:
        do = n >= min_samples
    if not do:
        return {
            "triggered": False,
            "n_samples": n,
            "result": None,
            "reason": f"反馈样本 {n} < 阈值 {min_samples}，未触发",
        }
    result = feedback_fn(symbol, store)
    return {
        "triggered": True,
        "n_samples": n,
        "result": result,
        "reason": f"反馈样本 {n} ≥ 阈值 {min_samples}，已触发再训练",
    }
