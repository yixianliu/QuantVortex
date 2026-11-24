# -*- coding: utf-8 -*-
"""第 5 期排版优化：预测页副图 Tab 化验收。

验证 PredictOpsPage 的「K线分析」内 MACD/KDJ/RSI 三个副图由垂直堆叠改为
副图选项卡（QTabWidget）后的行为契约：

- 副图页签存在（objectName="predict-sub-tab"），共 3 页，默认显示 MACD。
- 切换页签后 currentWidget 正确（KDJ/RSI），联动连接不因切换丢失。
- 「叠加全部副图」开关勾选后三图 reparent 到 _sub_stack、sub_tab 隐藏；
  取消勾选后还原，且信号连接与实例均不重建。
- 高度公式按模式分支：单图 min(340, avail//3) / 主图 min(420, avail//2)；
  叠加模式回退旧公式 min(260, avail//4) / min(360, avail//3)。
- set_theme 遍历仍覆盖三个副图实例（实例未重建），调用不崩。
- 副图 Tab 记忆：config 为 None 时降级会话内记忆（默认 0），不崩。
- _setup_tab_order 仍存在（既有 contract 断言）。
"""
from __future__ import annotations

import os

import pytest
from PyQt6.QtWidgets import QApplication, QTabWidget


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _proj_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def _build_page(qapp, monkeypatch, config=None):
    """构造 PredictOpsPage（禁用后台刷新保证断言确定性）。"""
    from unittest.mock import MagicMock
    from futures_quant.ui.predict_ops_page import PredictOpsPage

    monkeypatch.setattr(PredictOpsPage, "_base_refresh", lambda *a, **k: None)
    mdm = MagicMock()
    mdm.universe = [("rb", "螺纹钢", 1, "SHFE", 1000, 1.0)]
    page = PredictOpsPage(mdm, MagicMock(), config, None)
    return page


def _safe_close(qapp, page):
    """完整安全析构（沿用项目 qFatal 回归手法）。"""
    page.close()
    page.deleteLater()
    from PyQt6.QtCore import QEvent as _QE
    qapp.sendPostedEvents(None, _QE.Type.DeferredDelete)
    qapp.processEvents()
    import gc as _gc
    _gc.collect()
    qapp.sendPostedEvents(None, _QE.Type.DeferredDelete)
    qapp.processEvents()


# ─────────────────────────────────────────────────────────────
# 1. 副图页签结构与默认页
# ─────────────────────────────────────────────────────────────

def test_sub_tab_exists_and_three_pages(qapp, monkeypatch):
    """副图页签存在、共 6 页、objectName 正确、默认显示 MACD。"""
    page = _build_page(qapp, monkeypatch)
    try:
        sub_tab = page.sub_tab
        assert isinstance(sub_tab, QTabWidget)
        assert sub_tab.objectName() == "predict-sub-tab"
        assert sub_tab.count() == 6, f"副图页签应含 6 页: {sub_tab.count()}"
        assert sub_tab.tabText(0) == "MACD"
        assert sub_tab.tabText(1) == "KDJ"
        assert sub_tab.tabText(2) == "RSI"
        assert sub_tab.tabText(3) == "DMI/ADX"
        assert sub_tab.tabText(4) == "CCI"
        assert sub_tab.tabText(5) == "VOL"
        assert sub_tab.currentIndex() == 0
        assert sub_tab.currentWidget() is page.macd
    finally:
        _safe_close(qapp, page)


def test_sub_tab_switch_current_widget(qapp, monkeypatch):
    """切换页签后 currentWidget 正确切换到 KDJ/RSI。"""
    page = _build_page(qapp, monkeypatch)
    try:
        page.sub_tab.setCurrentIndex(1)
        assert page.sub_tab.currentWidget() is page.kdj
        page.sub_tab.setCurrentIndex(2)
        assert page.sub_tab.currentWidget() is page.rsi
        page.sub_tab.setCurrentIndex(0)
        assert page.sub_tab.currentWidget() is page.macd
    finally:
        _safe_close(qapp, page)


# ─────────────────────────────────────────────────────────────
# 2. 联动连接不因切换丢失
# ─────────────────────────────────────────────────────────────

def test_hover_linkage_survives_tab_switch(qapp, monkeypatch):
    """副图页签切换后，macd.hover_fraction 仍同步主图十字线。"""
    page = _build_page(qapp, monkeypatch)
    try:
        # 主图需先有数据，set_hover_fraction 才会把占比映射为索引（否则 _hover 恒 -1）
        bars = [{"datetime": f"2026-01-{(i % 28) + 1:02d}", "open": 100 + i,
                 "high": 105 + i, "low": 95 + i, "close": 102 + i,
                 "volume": 1000 + i} for i in range(80)]
        page.chart.set_data(bars)
        page.sub_tab.setCurrentIndex(1)  # 当前页为 KDJ，macd 不可见
        page.macd.hover_fraction.emit(0.4)
        qapp.processEvents()
        assert page.chart._hover != -1, "副图切换后 macd hover 仍应同步主图十字"
    finally:
        _safe_close(qapp, page)


# ─────────────────────────────────────────────────────────────
# 3. 叠加全部副图开关
# ─────────────────────────────────────────────────────────────

def test_sub_stack_mode_reparent_and_restore(qapp, monkeypatch):
    """勾选「叠加全部副图」后三图 reparent 到 _sub_stack、sub_tab 隐藏。"""
    page = _build_page(qapp, monkeypatch)
    try:
        assert page._sub_stack_mode is False
        page._sub_stack_chk.setChecked(True)
        qapp.processEvents()
        assert page._sub_stack_mode is True
        # 页面未 show 时 isVisible() 依赖祖先，用 isVisibleTo(page) 判可见性
        assert page.sub_tab.isVisibleTo(page) is False
        assert page._sub_stack.isVisibleTo(page) is True
        for s in (page.macd, page.kdj, page.rsi):
            assert s.parent() is page._sub_stack, \
                f"{s.objectName()} 应 reparent 到叠加容器"
        # 取消勾选还原：sub_tab 显示、三图回到 sub_tab 各页
        page._sub_stack_chk.setChecked(False)
        qapp.processEvents()
        assert page._sub_stack_mode is False
        assert page.sub_tab.isVisibleTo(page) is True
        assert page._sub_stack.isVisibleTo(page) is False
        assert page.sub_tab.currentWidget() is page.macd
    finally:
        _safe_close(qapp, page)


def test_set_theme_survives_after_reparent(qapp, monkeypatch):
    """reparent 后 set_theme 遍历仍覆盖三副图实例（实例未重建），不崩。"""
    page = _build_page(qapp, monkeypatch)
    try:
        page._sub_stack_chk.setChecked(True)
        qapp.processEvents()
        page.set_theme("dark")
        qapp.processEvents()
        # 实例未被重建，引用仍一致
        assert page.sub_tab.count() == 0  # 叠加模式：sub_tab 页已移除
        assert page.macd.parent() is page._sub_stack
    finally:
        _safe_close(qapp, page)


# ─────────────────────────────────────────────────────────────
# 4. 高度公式按模式分支
# ─────────────────────────────────────────────────────────────

def test_chart_heights_single_mode(qapp, monkeypatch):
    """单副图 Tab 模式：副图 min(340, avail//3)、主图 min(420, avail//2)。"""
    from futures_quant.ui.responsive_layout import get_layout_manager

    page = _build_page(qapp, monkeypatch)
    try:
        avail = max(480, int(get_layout_manager().height))
        exp_sub = min(340, max(200, avail // 3))
        exp_chart = min(420, max(280, avail // 2))
        assert page.macd.minimumHeight() == exp_sub
        assert page.kdj.minimumHeight() == exp_sub
        assert page.rsi.minimumHeight() == exp_sub
        assert page.chart.minimumHeight() == exp_chart
    finally:
        _safe_close(qapp, page)


def test_chart_heights_stack_mode(qapp, monkeypatch):
    """叠加模式：回退旧公式 min(260, avail//6)、min(360, avail//3)。"""
    from futures_quant.ui.responsive_layout import get_layout_manager

    page = _build_page(qapp, monkeypatch)
    try:
        page._sub_stack_chk.setChecked(True)
        qapp.processEvents()
        avail = max(480, int(get_layout_manager().height))
        exp_sub = min(260, max(120, avail // 6))
        exp_chart = min(360, max(240, avail // 3))
        assert page.macd.minimumHeight() == exp_sub
        assert page.chart.minimumHeight() == exp_chart
    finally:
        _safe_close(qapp, page)


# ─────────────────────────────────────────────────────────────
# 5. Tab 记忆（config=None 降级 + 会话内记忆）
# ─────────────────────────────────────────────────────────────

def test_sub_tab_memory_without_config(qapp, monkeypatch):
    """config=None 时降级为会话内记忆（默认 0），不崩。"""
    page = _build_page(qapp, monkeypatch, config=None)
    try:
        assert page._last_sub_tab == 0
        page.sub_tab.setCurrentIndex(2)
        assert page._last_sub_tab == 2  # _on_sub_tab_changed 已记录
    finally:
        _safe_close(qapp, page)


def test_sub_tab_memory_restored_from_config(qapp, monkeypatch, tmp_path):
    """config（ConfigManager）存在时从 config 恢复上次页签。"""
    import json
    from futures_quant.storage.config_manager import ConfigManager

    defaults = tmp_path / "settings.json"
    defaults.write_text(json.dumps({"ui": {"predict_ops": {"sub_tab": 1}}}),
                        encoding="utf-8")
    user = tmp_path / "user_settings.json"
    cfg = ConfigManager(defaults_path=str(defaults), user_path=str(user))
    page = _build_page(qapp, monkeypatch, config=cfg)
    try:
        assert page.sub_tab.currentIndex() == 1, "应从 config 恢复页签 1（KDJ）"
        assert page._last_sub_tab == 1
    finally:
        _safe_close(qapp, page)


# ─────────────────────────────────────────────────────────────
# 6. contract 兼容
# ─────────────────────────────────────────────────────────────

def test_setup_tab_order_exists(qapp, monkeypatch):
    """_setup_tab_order 方法存在（既有 test_ux_contracts 契约）。"""
    page = _build_page(qapp, monkeypatch)
    try:
        assert callable(getattr(page, "_setup_tab_order", None))
    finally:
        _safe_close(qapp, page)
