"""store=None 守护单元测试：验证 PredictOpsPage / ScreeningPage 在 AnalysisStore
未就绪时的 _require_store() 守护是否正确拦截核心操作。

M4-10 懒连接：页面在 store 为 None 时应可正常构建，且
_run_prediction / _run_replay / _run_screen / _refresh_reliability / _run /
_on_collect 等核心方法应被 _require_store() 拦截，避免 None.xxx 抛出
AttributeError。

注意：BasePage.store 是延迟解析的 @property，传入 store=None 构造后，
首次访问 self.store 会触发 _resolve_store()。测试中通过 monkeypatch
把 _resolve_store 打桩为返回 None，模拟“数据存储尚未就绪”场景。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pandas as pd
import pytest
from PyQt6.QtWidgets import QApplication

from futures_quant.ui.pages import BasePage
from futures_quant.ui.predict_ops_page import PredictOpsPage
from futures_quant.ui.screening_page import ScreeningPage

# ---------------------------------------------------------------------------
# 全局 Qt 应用（与 _test_data_page.py 保持一致的模式）
# ---------------------------------------------------------------------------
app = QApplication.instance() or QApplication([])


class FakeMDM:
    """最小化行情中枢替身：仅提供页面构建所需的属性/方法。

    守护测试不触及 get_bars，但页面构建期会访问 mdm.universe，
    因此需提供非空列表，且元素支持 r[0]/r[1]/r[2] 索引。
    """

    source_label = "测试源"
    status = "已连接"
    universe = [
        ("rb", "螺纹钢", "黑色系", "SHFE", 10, 1, 0),
        ("cu", "铜", "有色", "SHFE", 5, 10, 0),
    ]

    def get_bars(self, sym, period, limit=130):
        return pd.DataFrame()


# ---------------------------------------------------------------------------
# 测试夹果：store 未就绪（_resolve_store 返回 None）时构造页面
# ---------------------------------------------------------------------------
@pytest.fixture
def predict_page(monkeypatch):
    """store 未就绪时的 PredictOpsPage 实例。"""
    monkeypatch.setattr(BasePage, "_resolve_store", staticmethod(lambda: None))
    page = PredictOpsPage(FakeMDM(), None)
    return page


@pytest.fixture
def screening_page(monkeypatch):
    """store 未就绪时的 ScreeningPage 实例。"""
    monkeypatch.setattr(BasePage, "_resolve_store", staticmethod(lambda: None))
    page = ScreeningPage(FakeMDM(), None)
    return page


# ===========================================================================
# PredictOpsPage：store=None 守护
# ===========================================================================
class TestPredictOpsStoreNone:
    def test_init_ok_with_store_none(self, predict_page):
        """store=None 时页面可正常构建，不抛异常。"""
        assert predict_page.store is None
        assert predict_page.PAGE_KEY == "predict_ops"

    def test_require_store_returns_false(self, predict_page):
        """store 为 None 时 _require_store() 返回 False。"""
        assert predict_page._require_store() is False

    def test_run_prediction_blocks_when_store_none(self, predict_page):
        """store 为 None 时 _run_prediction() 被拦截：start_btn 保持启用，文本不变。"""
        btn = predict_page.start_btn
        assert btn.isEnabled()
        assert btn.text() == "🚀 开始预测"
        app.processEvents()

        predict_page._run_prediction()
        app.processEvents()

        # 被拦截后按钮状态不应改变（未进入预测流程）
        assert btn.isEnabled()
        assert btn.text() == "🚀 开始预测"

    def test_run_replay_blocks_when_store_none(self, predict_page):
        """store 为 None 时 _run_replay() 被拦截：replay_btn 保持启用，_replaying 为 False。"""
        btn = predict_page.replay_btn
        assert btn.isEnabled()
        assert not getattr(predict_page, "_replaying", False)
        app.processEvents()

        predict_page._run_replay()
        app.processEvents()

        assert btn.isEnabled()
        assert not getattr(predict_page, "_replaying", False)

    def test_run_screen_blocks_when_store_none(self, predict_page):
        """store 为 None 时 _run_screen() 被拦截：不抛异常，_results 保持为空列表。"""
        assert predict_page._results == []
        assert predict_page._cats == []

        predict_page._run_screen()
        app.processEvents()

        # 被拦截后缓存和结果均不应被修改
        assert predict_page._results == []
        assert predict_page._cats == []
        assert predict_page._screen_cache is None

    def test_refresh_reliability_blocks_when_store_none(self, predict_page):
        """store 为 None 时 _refresh_reliability() 被拦截：不抛异常，直接返回。"""
        # 不应抛出 AttributeError（reliability_calibration(None, ...) 会崩溃）
        predict_page._refresh_reliability()
        app.processEvents()
        # 方法安全返回，无异常


# ===========================================================================
# ScreeningPage：store=None 守护
# ===========================================================================
class TestScreeningStoreNone:
    def test_init_ok_with_store_none(self, screening_page):
        """store=None 时页面可正常构建，不抛异常。"""
        assert screening_page.store is None
        assert screening_page.PAGE_KEY == "screening"

    def test_require_store_returns_false(self, screening_page):
        """store 为 None 时 _require_store() 返回 False。"""
        assert screening_page._require_store() is False

    def test_run_blocks_when_store_none(self, screening_page):
        """store 为 None 时 _run() 被拦截：run_btn 保持启用，文本不变。"""
        btn = screening_page.run_btn
        assert btn.isEnabled()
        assert btn.text() == "开始筛选"
        app.processEvents()

        screening_page._run()
        app.processEvents()

        assert btn.isEnabled()
        assert btn.text() == "开始筛选"

    def test_on_collect_blocks_when_store_none(self, screening_page):
        """store 为 None 时 _on_collect() 被拦截：不抛异常，收集按钮保持不可见。"""
        btn = screening_page.collect_btn
        app.processEvents()

        screening_page._on_collect()
        app.processEvents()

        # 被拦截后不应抛异常；_build 中 collect_btn 已 setVisible(False)
        assert not btn.isVisible()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
