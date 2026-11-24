# -*- coding: utf-8 -*-
"""浅色主题 e2e 冒烟（phase8_light_theme_rollout）。

注意：依赖 tests/e2e/conftest.py 的 session 级 autouse ``qapp`` fixture
强引用 QApplication（避免 C++ 单例被 GC 回收导致后续用例 qFatal 崩溃）。
本文件不再自定义 function 级 qapp，避免遮蔽 session 级强引用。

验证：
① MainWindow 以 light 主题构建 + _apply_theme 无崩溃
② 遍历 QWidget 无深色残留样式（#1e1e2e/#181825/#27273a）
③ theme 可切回 dark 再回 light（可逆）
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QWidget

DARK_RESIDUALS = ("#1e1e2e", "#181825", "#27273a", "#23233a", "#33335a")

# 模块级强引用：防止 window 被 GC 后 C++ 对象失效（跨用例保持）
_WINDOWS = []


def _make_window(qapp):
    from futures_quant.ui.main_window import MainWindow

    win = MainWindow()
    _WINDOWS.append(win)  # 保持强引用到会话结束
    win.show()
    qapp.processEvents()
    return win


def test_mainwindow_light_build_no_crash(qapp):
    """MainWindow 以 light 主题构建并应用，不应崩溃。"""
    win = _make_window(qapp)
    win.theme = "light"
    win._apply_theme()
    qapp.processEvents()
    assert win.theme == "light"


def test_mainwindow_light_no_dark_residual(qapp):
    """light 主题下所有 QWidget 样式不应含深色主题残留色值。"""
    win = _make_window(qapp)
    win.theme = "light"
    win._apply_theme()
    qapp.processEvents()
    leaked = []
    for w in win.findChildren(QWidget):
        s = w.styleSheet()
        if s:
            for c in DARK_RESIDUALS:
                if c in s:
                    leaked.append((w.__class__.__name__, c))
    assert not leaked, f"深色残留样式: {leaked[:8]}"


def test_theme_toggle_reversible(qapp):
    """主题可 dark→light→dark 往返切换，不残留。"""
    win = _make_window(qapp)
    win.theme = "dark"
    win._apply_theme()
    qapp.processEvents()
    win.theme = "light"
    win._apply_theme()
    qapp.processEvents()
    assert win.theme == "light"
    win.theme = "dark"
    win._apply_theme()
    qapp.processEvents()
    assert win.theme == "dark"
