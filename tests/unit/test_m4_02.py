# -*- coding: utf-8 -*-
"""M4-02 验收（pytest 版）：修复 MarketPage 必崩 + 孤儿页面处置。

对照原始散落脚本 tests/test_m4_02.py 改写：
  · main() + sys.exit(main()) → pytest 函数；
  · check(cond,msg) → assert；行为契约不变；
  · 页面构造副作用（AnalysisStore 落盘）重定向到 TMP（conftest 已设），
    不污染真实数据目录。

验收点：
  1. pages.py 全部页面类可构造（offscreen 冒烟 rc=0）；
  2. main_window.py 死导入 ValidatePage 已移除；LogPage 仍被导入；
  3. MarketPage._build_alert_center 签名接受 margin 形参（修复 NameError 根因）；
  4. 孤儿页 MarketPage/PredictPage/PanoramaPage 标注 @deprecated；
     IndicatorPage/ValidatePage/LogPage 不标注（M4-11 / 仍在使用）；
  5. BasePage._page_margin 已新增；pages._deprecated 装饰器已定义。
"""
import os

os.environ.setdefault("QUANTVORTEX_NO_PERSIST", "1")

import inspect
import re

import pytest
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication

PAGE_CLASSES = [
    "MarketPage", "IndicatorPage", "PredictPage",
    "PanoramaPage", "ValidatePage", "LogPage",
]
# 预期 @deprecated 标记：孤儿页 True，活跃页 False
DEPRECATED_EXPECT = {
    "MarketPage": True, "PredictPage": True, "PanoramaPage": True,
    "IndicatorPage": False, "ValidatePage": False, "LogPage": False,
}


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    yield a


@pytest.fixture(scope="module")
def pages_env(app):
    from futures_quant.data.market_data import MarketDataManager
    from futures_quant.storage.analysis_store import AnalysisStore
    import futures_quant.ui.pages as P

    mdm = MarketDataManager(source="synthetic")
    db_path = os.path.join(os.environ.get("TMP", "/tmp"), "m4_02_pages.db")
    db_path = os.path.abspath(db_path)
    if os.path.exists(db_path):
        try:
            os.remove(db_path)
        except OSError:
            pass
    store = AnalysisStore(path=db_path)
    yield P, mdm, store
    store.close()
    try:
        if os.path.exists(db_path):
            os.remove(db_path)
    except OSError:
        pass


@pytest.mark.parametrize("cls_name", PAGE_CLASSES)
def test_page_class_constructs(pages_env, cls_name):
    P, mdm, store = pages_env
    Cls = getattr(P, cls_name)
    app = QApplication.instance()
    if app is not None:
        # 修复 qFatal(0xC0000409)：前置模块（test_ux_contracts 等构造
        # MainWindow）析构后，QGestureManager 下残留 30 个 QPanGesture
        # （Qt offscreen 不清理手势，不可 deleteLater——会 0xC0000005）。
        # 本测试构造大页面（MarketPage 等 500+ widget）时 Qt 处理这些
        # 残留手势的 pending 事件 → 访问已析构 MainWindow 关联 → qFatal。
        # 构造前清空全部 pending 事件（含手势 MetaCall / DeferredDelete），
        # 阻断残留手势事件被处理，使大页面构造在干净队列上进行。
        try:
            from PyQt6.QtCore import QCoreApplication as _QCA
            _QCA.removePostedEvents(None, 0)
        except Exception:  # noqa: BLE001
            pass
    page = Cls(mdm, store, config=None, session=None)
    page.set_theme("dark")
    page.set_theme("light")
    page.set_theme("dark")
    app = QApplication.instance()
    if app is not None:
        # 修复 qFatal(0xC0000409)：析构前先 flush 挂起事件
        # （LayoutRequest/Polish/Show，set_theme 3 次触发）。若直接
        # deleteLater+sendPostedEvents，析构序列处理这些 pending 事件时
        # 访问已部分析构的子 widget → qFatal。先 processEvents 消费干净。
        app.processEvents()
    page.closeEvent(QCloseEvent())
    # 修复 qFatal(0xC0000409)：孤儿页面（parent=None）仅 closeEvent 不析构，
    # Python 引用环（set_theme 绑定闭包信号持有 self）需 GC 才回收，且析构时机
    # 随机（进程退出时与 m4_01 win 析构竞争 Qt 全局堆）。deleteLater +
    # sendPostedEvents 强制析构，消除随机析构竞态。
    page.deleteLater()
    if app is not None:
        from PyQt6.QtCore import QEvent
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        # 释放 Python 引用环后补一轮析构（页面内 C++ 信号槽持有闭包）
        import gc as _gc
        _gc.collect()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    # 构造/主题/关闭均未抛异常即视为通过
    assert page is not None
    # 修复 qFatal(0xC0000409)：测试局部 ``page`` 在函数返回后仍被 pytest 的
    # fixture 返回值/局部引用缓存强引用，gc.collect() 不释放 → 大页面 C++ 对象
    # 永不析构 → obj 残留线性累积（7→8→20…）→ 构造下一页面时 Qt 堆损坏 →
    # qFatal(0xC0000409)。显式 del page 释放最后强引用后补强制析构，
    # 使 C++ 对象真正析构，残留归零。
    try:
        del page
    except Exception:  # noqa: BLE001
        pass
    try:
        import gc as _gc2
        _gc2.collect()
        if app is not None:
            from PyQt6.QtCore import QEvent as _QE2
            app.sendPostedEvents(None, _QE2.Type.DeferredDelete)
            app.processEvents()
            from PyQt6.QtCore import QCoreApplication as _QCA
            _QCA.removePostedEvents(None, 0)
    except Exception:  # noqa: BLE001
        pass


def test_build_alert_center_has_margin_param(pages_env):
    P, _m, _s = pages_env
    sig = inspect.signature(P.MarketPage._build_alert_center)
    assert "margin" in sig.parameters, \
        "MarketPage._build_alert_center 应接受 margin 形参（修复 NameError 根因）"
    assert sig.parameters["margin"].default is None, \
        "_build_alert_center(margin=None) 默认值应为 None"


@pytest.mark.parametrize("cls_name", PAGE_CLASSES)
def test_deprecated_marker(pages_env, cls_name):
    P, _m, _s = pages_env
    Cls = getattr(P, cls_name)
    actual = getattr(Cls, "__deprecated__", False)
    expected = DEPRECATED_EXPECT[cls_name]
    assert actual is expected, \
        f"{cls_name}.__deprecated__ 应为 {expected}，实测 {actual}"


def test_main_window_no_validatepage_death_import():
    mw_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))),
        "futures_quant", "ui", "main_window.py",
    )
    with open(mw_path, "r", encoding="utf-8") as fh:
        mw_src = fh.read()
    bad = re.search(r"from\s+\.pages\s+import[^\n]*ValidatePage", mw_src)
    assert bad is None, "main_window.py 仍从 .pages 导入 ValidatePage（死导入未移除）"
    ok = re.search(r"from\s+\.pages\s+import[^\n]*LogPage", mw_src)
    assert ok is not None, "main_window.py 未导入 LogPage（活跃页面不应被移除）"


def test_basepage_has_page_margin(pages_env):
    P, _m, _s = pages_env
    assert hasattr(P.BasePage, "_page_margin"), "BasePage._page_margin 应已新增"


def test_pages_deprecated_decorator_callable(pages_env):
    P, _m, _s = pages_env
    assert callable(getattr(P, "_deprecated", None)), "pages._deprecated 装饰器应已定义"
