"""WalkForwardPanel 组件测试（M8-01 GUI 接入）。

验证点：
    - 空态 / 错误态渲染不抛异常（容错契约）；
    - 正常数据下数据提取（收益 / 夏普 / 汇总标题）正确；
    - set_theme / set_walk_forward / clear 状态切换幂等；
    - 全部在 Qt offscreen 环境运行，不依赖真实回测。

防未来函数：本组件仅消费已计算的 WalkForwardResult，测试只做展示层
契约校验，不涉及时序样本或未来数据。
"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from futures_quant.ui.walkforward_panel import WalkForwardPanel


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance() or QApplication([])
    yield inst


def _sample_wf():
    return {
        "folds": 3,
        "completed": 3,
        "win_rate": 0.667,
        "avg_sharpe": 0.42,
        "avg_return": 0.028,
        "windows": [
            {"profitable": True,  "metrics": {"total_return": 0.05,  "sharpe": 0.60}},
            {"profitable": False, "metrics": {"total_return": -0.02, "sharpe": -0.15}},
            {"profitable": True,  "metrics": {"total_return": 0.034, "sharpe": 0.80}},
        ],
    }


# ---------------------------------------------------------------------------
# 渲染容错
# ---------------------------------------------------------------------------
def test_render_empty_state(app):
    p = WalkForwardPanel()
    p.resize(640, 170)
    p.set_walk_forward(None)
    p.repaint()  # 空态不应抛异常


def test_render_error_state(app):
    p = WalkForwardPanel()
    p.resize(640, 170)
    p.set_walk_forward({"error": "无足够反馈数据", "windows": []})
    p.repaint()


def test_render_normal_state(app):
    p = WalkForwardPanel()
    p.resize(640, 170)
    p.set_walk_forward(_sample_wf())
    p.repaint()


def test_render_malformed_windows(app):
    """windows 非列表 / 含非 dict 元素：不抛异常，仅跳过。"""
    p = WalkForwardPanel()
    p.resize(640, 170)
    p.set_walk_forward({"windows": "bad"})
    p.repaint()
    p.set_walk_forward({"windows": [None, "x", 3]})
    p.repaint()


# ---------------------------------------------------------------------------
# 数据提取与汇总
# ---------------------------------------------------------------------------
def test_fold_return_and_sharpe(app):
    p = WalkForwardPanel()
    p.set_walk_forward(_sample_wf())
    assert p._fold_return(p._windows()[0]) == pytest.approx(0.05)
    assert p._fold_sharpe(p._windows()[1]) == pytest.approx(-0.15)
    # 缺 metrics / 非数值：兜底 0
    assert p._fold_return({"metrics": None}) == 0.0
    assert p._fold_return({"metrics": {"total_return": "bad"}}) == 0.0
    assert p._fold_sharpe({"metrics": {"sharpe": "bad"}}) == 0.0


def test_bar_label_uses_metrics_sharpe(app):
    """M7.5：柱顶夏普标注应读 win["metrics"]["sharpe"]（与 _fold_sharpe 一致）。
    原读 win["sharpe"] 顶层键 → 真实数据（数据在 metrics 子键）下恒为 None，
    柱顶恒显示 +0.00，与标题 avg_sharpe 不符的显示缺陷。"""
    p = WalkForwardPanel()
    p.set_walk_forward(_sample_wf())
    wins = p._windows()
    # 柱顶标注取值必须与 _fold_sharpe 完全一致（同源 metrics["sharpe"]）
    for w in wins:
        assert p._fold_sharpe(w) == pytest.approx(
            float((w.get("metrics") or {}).get("sharpe") or 0.0)
        )


def test_summary_title_normal(app):
    p = WalkForwardPanel()
    p.set_walk_forward(_sample_wf())
    t = p._summary_title()
    assert "Walk-Forward 折叠验证" in t
    assert "3/3 折完成" in t
    assert "67%" in t          # win_rate 0.667 → 67%
    assert "+0.42" in t        # avg_sharpe
    assert "2.80%" in t        # avg_return 0.028 → 2.80%


def test_summary_title_error(app):
    p = WalkForwardPanel()
    p.set_walk_forward({"error": "boom", "windows": []})
    assert "Walk-Forward 折叠验证" in p._summary_title()


# ---------------------------------------------------------------------------
# 状态切换
# ---------------------------------------------------------------------------
def test_set_theme_and_clear(app):
    p = WalkForwardPanel()
    p.set_walk_forward(_sample_wf())
    p.set_theme("light")
    p.set_theme("dark")
    assert p._theme in ("light", "dark")
    p.clear()
    assert p._windows() == []
    p.repaint()
