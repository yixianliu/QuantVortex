# -*- coding: utf-8 -*-
"""回归测试：预测结论层对 NumPy 数组的防御（防 ValueError）。

背景（崩溃现场）：
    predict_ops_page.py _update_conclusion_layers 里
        up_band = res.get("upper") or []
    ai.predictor 返回的 upper/lower 是 np.ndarray，`or []` 会对非空数组做
    真值判断，抛出:
        ValueError: The truth value of an array with more than one element is
        ambiguous. Use a.any() or a.all()

修复：统一改为显式 None 判断（`x = res.get(...); if x is None: x = []`），
    后续用 len() 判空，不再对 ndarray 做真值判断。

本测试直接构造 PredictOpsPage（offscreen），调用 _update_conclusion_layers，
覆盖三类场景：
    1. upper/lower/forecast 均为 np.ndarray（真实 predictor 产物）→ 不抛错，
       ② 概率区间行正常渲染，③ 置信水平行正常；
    2. upper/lower 为 None（老/降级结果）→ 走「未生成区间」分支，不抛错；
    3. 概率带灌图路径（_draw_prob_band 所在分支）收到 ndarray 也不抛错。

运行：
    python -m pytest tests/unit/test_predict_conclusion_array_guard.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QUANTVORTEX_NO_PERSIST", "1")

_PROJ = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJ not in sys.path:
    sys.path.insert(0, _PROJ)

import numpy as np  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402


def _make_page():
    """构造预测页（合成数据源 + 临时库），返回 (page, store, db_path)。"""
    from futures_quant.data.market_data import MarketDataManager
    from futures_quant.storage.analysis_store import AnalysisStore
    from futures_quant.ui.predict_ops_page import PredictOpsPage

    # 绝对路径指向系统临时目录，避免相对路径被 normalize_data_path 落到 data/
    tmpdir = tempfile.gettempdir()
    db_path = os.path.join(tmpdir, f"qv_arrguard_{os.getpid()}.db")
    mdm = MarketDataManager(source="synthetic")
    store = AnalysisStore(path=db_path)
    page = PredictOpsPage(mdm, store, config=None, session=None)
    return page, store, db_path


def _nd_res() -> dict:
    """模拟 ai.predictor 的真实产物：forecast 为 list，upper/lower 为 ndarray。"""
    last = 3500.0
    fc = [last]
    up = [last]
    lo = [last]
    for h in range(1, 13):
        cum = 0.005 * h
        sigma = 0.01 * np.sqrt(h)
        fc.append(last * np.exp(cum))
        up.append(last * np.exp(cum + sigma))
        lo.append(last * np.exp(cum - sigma))
    return {
        "forecast": fc,
        "upper": np.array(up),  # 关键：ndarray 触发原崩溃
        "lower": np.array(lo),
        "p_up": 0.8,
        "regime": "趋势行情",
        "horizon": 12,
        "last_close": last,
        "expected_return_pct": 0.05,
    }


def _empty_oos() -> dict:
    return {
        "n": 0, "hit_rate": None, "base_rate": None,
        "ci_low": None, "ci_high": None, "significant": False, "usable": False,
    }


def test_upper_lower_ndarray_does_not_raise():
    """回归核心：upper/lower 为 ndarray 时 _update_conclusion_layers 不再抛 ValueError。"""
    app = QApplication.instance() or QApplication(sys.argv)
    page, store, db_path = _make_page()
    try:
        # 预置覆盖率缓存，避免 _kick_interval_coverage 起后台线程干扰断言
        page._cov_cache = {"coverage": 0.62, "n": 100, "reason": None}
        res = _nd_res()
        # 原实现在此行抛 ValueError；修复后应正常返回
        page._update_conclusion_layers(res, conf=0.62, calib_info=None,
                                       low_conf=False, oos=_empty_oos(), df=None)
        # ② 概率区间行应渲染出上下界数值（不再落到「未生成」分支）
        band_txt = page.layer_labels["band"].text()
        assert "未生成" not in band_txt, f"② 区间行误入未生成分支: {band_txt}"
        assert "概率区间" in band_txt, f"② 区间行未渲染: {band_txt}"
        # ③ 置信水平行存在
        assert "置信水平" in page.layer_labels["conf"].text()
        print("PASS: ndarray upper/lower 不再抛错，②③行渲染正常")
    finally:
        _cleanup(page, store, db_path)


def test_upper_lower_none_degrades_gracefully():
    """upper/lower 为 None（老/降级结果）时走「未生成区间」分支，不抛错。"""
    app = QApplication.instance() or QApplication(sys.argv)
    page, store, db_path = _make_page()
    try:
        page._cov_cache = {"coverage": None, "n": 0, "reason": "无样本"}
        res = _nd_res()
        res["upper"] = None
        res["lower"] = None
        page._update_conclusion_layers(res, conf=0.5, calib_info=None,
                                       low_conf=False, oos=_empty_oos(), df=None)
        assert "未生成" in page.layer_labels["band"].text(), \
            f"upper/lower=None 应显示未生成: {page.layer_labels['band'].text()}"
        print("PASS: upper/lower=None 走未生成分支，不抛错")
    finally:
        _cleanup(page, store, db_path)


def test_forecast_ndarray_does_not_raise():
    """forecast 本身为 ndarray 时同样不应抛错（同源防御）。"""
    app = QApplication.instance() or QApplication(sys.argv)
    page, store, db_path = _make_page()
    try:
        page._cov_cache = {"coverage": 0.62, "n": 100, "reason": None}
        res = _nd_res()
        res["forecast"] = np.array(res["forecast"])  # 关键：forecast 也变 ndarray
        page._update_conclusion_layers(res, conf=0.62, calib_info=None,
                                       low_conf=False, oos=_empty_oos(), df=None)
        assert "概率区间" in page.layer_labels["band"].text()
        print("PASS: forecast 为 ndarray 不抛错")
    finally:
        _cleanup(page, store, db_path)


def test_update_calibration_tab_ndarray_does_not_raise():
    """概率校准 Tab 灌图路径：upper/lower/forecast 为 ndarray 时 _draw_prob_band 不抛错。"""
    app = QApplication.instance() or QApplication(sys.argv)
    page, store, db_path = _make_page()
    try:
        res = _nd_res()
        # 关键：把 forecast 也设为 ndarray（真实 predictor 产物可能如此），
        # 验证 3142 区域 `or []` 修复后 _update_calibration_tab 不崩。
        res["forecast"] = np.array(res["forecast"])
        page._update_calibration_tab(res, conf=0.62, calib_info=None)
        assert len(page.prob_band._series) >= 1, "概率带中枢未灌入"
        assert len(page.prob_band._bands) >= 1, "概率带置信带未灌入"
        print("PASS: 概率校准 Tab 收到 ndarray 不抛错，中枢+置信带已灌入")
    finally:
        _cleanup(page, store, db_path)


def _cleanup(page, store, db_path):
    try:
        page.close()
    except Exception:
        pass
    try:
        store.close()
    except Exception:
        pass
    # 清临时 db + 可能的 journal/wal 残留（含 data/ 目录误落盘产物）
    import glob
    for pattern in (
        f"{db_path}*",
        os.path.join(_PROJ, "data", f"qv_arrguard_{os.getpid()}*"),
    ):
        for f in glob.glob(pattern):
            try:
                os.remove(f)
            except OSError:
                pass


if __name__ == "__main__":
    test_upper_lower_ndarray_does_not_raise()
    test_upper_lower_none_degrades_gracefully()
    test_forecast_ndarray_does_not_raise()
    test_update_calibration_tab_ndarray_does_not_raise()
    print("=" * 60)
    print("结论层数组防御回归：全部通过 ✅")
