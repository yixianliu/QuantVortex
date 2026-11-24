# -*- coding: utf-8 -*-
"""浅色主题默认化验收（phase8_light_theme_rollout 单元测试）。

覆盖：
① 默认主题 = light：UIConfig().theme / widgets.THEME / settings.json
② 浅色 token WCAG 对比度 ≥ 4.5（相对亮度公式）
③ build_qss("light") 无占位符残留、无深色硬编码残留
④ diagnostics_dialog._palette(theme) 随主题返回语义色（light/dark 区分）
"""
from __future__ import annotations

import json
import os
import re

import pytest


def _luminance(hexcolor: str) -> float:
    from PyQt6.QtGui import QColor

    c = QColor(hexcolor)
    r, g, b = c.red() / 255.0, c.green() / 255.0, c.blue() / 255.0

    def _lin(x: float) -> float:
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _contrast(fg: str, bg: str) -> float:
    la, lb = _luminance(fg), _luminance(bg)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


# ─────────────────────────────────────────────────────────────
# ① 默认主题 = light
# ─────────────────────────────────────────────────────────────

def test_default_theme_is_light_in_config():
    """UIConfig 默认主题应为 light。"""
    from futures_quant.config.settings import UIConfig

    assert UIConfig().theme == "light"


def test_default_theme_is_light_in_widgets():
    """应用 light 主题后 widgets.THEME 应为 light（模块级兜底为 light，且 apply_design 同步写回）。

    注意：widgets.THEME 是运行时全局，其他测试（如 test_m4_04 / test_m6_05）
    可能把它留在 "dark"。这里先显式 apply_design("light") 建立确定前置，
    验证「应用 light 后全局 THEME 恒为 light」这一不变量，而非依赖模块加载初值，
    避免测试顺序耦合导致误判。
    """
    import futures_quant.ui.widgets as W
    from futures_quant.ui.design_system import apply_design

    apply_design("light")
    assert W.THEME == "light"


def test_settings_json_theme_is_light():
    """config/settings.json 的 ui.theme 应为 light（与代码默认一致）。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(root, "config", "settings.json")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    assert cfg.get("ui", {}).get("theme") == "light"


# ─────────────────────────────────────────────────────────────
# ② 浅色 token WCAG 对比度
# ─────────────────────────────────────────────────────────────

def test_light_tokens_meet_wcag_aa():
    """浅色主题核心文本/背景对比度应 ≥ 4.5（AA）。"""
    from futures_quant.ui.design_system import design_tokens

    t = design_tokens("light")
    cases = [
        ("text/bg", t["text"], t["bg"]),
        ("sub/bg", t["sub"], t["bg"]),
        ("text/card", t["text"], t["card"]),
        ("sub/card", t["sub"], t["card"]),
        ("accent/白字", "#ffffff", t["accent"]),
        ("text/panel", t["text"], t["panel"]),
    ]
    for name, fg, bg in cases:
        ratio = _contrast(fg, bg)
        assert ratio >= 4.5, f"{name}: {fg}/{bg} 对比度 {ratio:.2f} < 4.5"


# ─────────────────────────────────────────────────────────────
# ③ build_qss("light") 无残留
# ─────────────────────────────────────────────────────────────

def test_build_qss_light_no_placeholder_or_dark_leak():
    """浅色 QSS 不应残留占位符（$...$）或深色主题专属色值。"""
    from futures_quant.ui.design_system import build_qss

    qss = build_qss("light")
    placeholders = re.findall(r"\$\w+\$", qss)
    assert not placeholders, f"占位符残留: {placeholders}"
    dark_leak = [c for c in ("#1e1e2e", "#181825", "#27273a", "#23233a", "#33335a") if c in qss]
    assert not dark_leak, f"深色残留色值: {dark_leak}"


# ─────────────────────────────────────────────────────────────
# ④ diagnostics_dialog._palette 随主题
# ─────────────────────────────────────────────────────────────

def test_diagnostics_palette_follows_theme():
    """_palette(theme) 应随主题返回可区分的语义色。"""
    from futures_quant.ui.diagnostics_dialog import _palette

    lp = _palette("light")
    dp = _palette("dark")
    assert lp["muted"] != dp["muted"], "浅/深 muted 应区分"
    assert lp["fail"] == dp["fail"], "fail 语义色可保持一致性（危险红）"
    # 浅色下 muted 应满足 AA 对比度
    ratio = _contrast(lp["muted"], lp["bg"])
    assert ratio >= 4.5, f"浅色 muted 对比度 {ratio:.2f} < 4.5"


def test_diagnostics_dialog_set_theme_restyles():
    """DiagnosticsDialog.set_theme 应就地重着色并更新 _theme。"""
    import os as _os

    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from futures_quant.ui.diagnostics_dialog import DiagnosticsDialog, _palette

    dlg = DiagnosticsDialog(context={}, auto_check=False)
    dlg.set_theme("light")
    assert dlg._theme == "light"
    assert "#f5f7fa" in dlg.styleSheet(), "对话框背景未随 light 主题更新"
    # 切回 dark 应可逆
    dlg.set_theme("dark")
    assert dlg._theme == "dark"
    lp = _palette("light")
    assert lp["bg"] == "#f5f7fa"
    # 修复 qFatal(0xC0000409)：完整安全析构（close 断信号环 +
    # deleteLater + sendPostedEvents + gc.collect 补一轮析构）。
    dlg.close()
    dlg.deleteLater()
    from PyQt6.QtCore import QEvent as _QE
    app.sendPostedEvents(None, _QE.Type.DeferredDelete)
    app.processEvents()
    import gc as _gc
    _gc.collect()
    app.sendPostedEvents(None, _QE.Type.DeferredDelete)
    app.processEvents()
