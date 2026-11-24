"""Walk-Forward 折叠验证可视化面板（M8-01 GUI 接入）。

功能
----
把 :meth:`futures_quant.app.evolution_boost.EvolutionBooster._walk_forward_validate`
返回的 ``WalkForwardResult`` 渲染为一张**纯 QPainter 自绘柱状图**：

    - 每折一个柱：验证段总收益率（红涨 / 绿跌）；
    - 柱上方标注该折夏普比率（>0 用主题色，<0 用降级色）；
    - 一条横向「零轴」参考线；折叠达标（profitable）用实心填充，
      未达标用斜线/空心填充，直观区分稳定窗口与失效窗口；
    - 顶部标题行内联展示汇总指标（完成折数 / 达标率 / 平均夏普 / 平均收益）。

设计约束
--------
    - 零额外依赖（仅 PyQt6 + QPainter），离线可跑；
    - 不修改上游 ``WalkForwardResult`` 契约，仅消费其字段；
    - 数据不足（无 windows / error）时渲染空态占位文案，不抛异常；
    - 主题统一走 ``design_system.design_tokens``，跟随全局深色/浅色切换。

防未来函数说明
--------------
本组件仅做**展示**，不产生任何交易信号或回测决策；所有数值均来自已完成的
Walk-Forward 验证结果，不存在使用未来数据的问题。

用法::

    panel = WalkForwardPanel()
    panel.set_walk_forward(wf_result)   # dict，结构见 WalkForwardResult
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QRectF
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QBrush
from PyQt6.QtWidgets import QWidget, QSizePolicy

from .design_system import design_tokens

# 默认固定高度（含标题行 + 绘图区），紧凑展示
_DEFAULT_HEIGHT = 170
_TITLE_H = 26        # 顶部汇总标题行
_ZERO_TICK_W = 38    # 左侧零轴标注留白
_PAD_TOP = 10        # 绘图区上边距（放柱顶夏普标注）
_PAD_BOTTOM = 18     # 绘图区下边距（放折号标签）
_PAD_RIGHT = 10      # 绘图区右边距


class WalkForwardPanel(QWidget):
    """自绘 Walk-Forward 逐折收益柱状图（含达标/失效视觉区分）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._wf: Optional[Dict[str, Any]] = None
        self._theme: str = "dark"
        self.setObjectName("walkForwardPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(_DEFAULT_HEIGHT)

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def set_theme(self, theme: str) -> None:
        """设置主题并重绘（由 main_window 主题切换联动调用）。"""
        self._theme = "light" if theme == "light" else "dark"
        self.update()

    def set_walk_forward(self, wf: Optional[Dict[str, Any]]) -> None:
        """绑定一份 WalkForwardResult（dict）；None 或含 error 时显示空态。"""
        self._wf = wf
        self.update()

    def clear(self) -> None:
        """清空数据，回到空态。"""
        self._wf = None
        self.update()

    # ------------------------------------------------------------------
    # 数据提取（容错，绝不抛异常）
    # ------------------------------------------------------------------
    def _windows(self) -> List[Dict[str, Any]]:
        if not self._wf:
            return []
        wins = self._wf.get("windows") or []
        if not isinstance(wins, list):
            return []
        return [w for w in wins if isinstance(w, dict)]

    def _error(self) -> str:
        if not self._wf:
            return ""
        return str(self._wf.get("error") or "")

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tk = design_tokens(self._theme)

        bg = QColor(tk.get("panel", "#181825"))
        painter.fillRect(self.rect(), bg)

        w = self.width()
        h = self.height()

        # 标题行：汇总指标内联
        painter.setFont(QFont("Microsoft YaHei", 8))
        painter.setPen(QColor(tk.get("text", "#dcdcdc")))
        title = self._summary_title()
        painter.drawText(QRectF(6, 2, w - 12, _TITLE_H - 4),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, title)

        wins = self._windows()
        if not wins:
            self._draw_empty(painter, tk, w, h)
            painter.end()
            return

        chart_top = _TITLE_H + _PAD_TOP
        chart_bottom = h - _PAD_BOTTOM
        chart_h = max(chart_bottom - chart_top, 1)
        plot_x0 = _ZERO_TICK_W
        plot_x1 = w - _PAD_RIGHT
        plot_w = max(plot_x1 - plot_x0, 1)

        # 计算收益值域（对称零轴，便于正负柱）
        rets = [self._fold_return(x) for x in wins]
        max_abs = max([abs(r) for r in rets] + [1e-6])
        scale = (plot_w * 0.5) / max_abs

        # 零轴横线
        zero_y = chart_top + chart_h * 0.5
        painter.setPen(QPen(QColor(tk.get("grid", "#2a2a3a")), 1))
        painter.drawLine(int(plot_x0), int(zero_y), int(plot_x1), int(zero_y))

        n = len(wins)
        slot_w = plot_w / n
        bar_w = max(slot_w * 0.55, 3.0)

        # 逐折柱
        for i, win in enumerate(wins):
            cx = plot_x0 + slot_w * i + slot_w * 0.5
            ret = rets[i]
            bar_h = abs(ret) * scale
            if bar_h < 1.0:
                bar_h = 1.0
            if ret >= 0:
                y0 = zero_y - bar_h
                color = QColor(tk.get("up", "#ff4757"))
            else:
                y0 = zero_y
                color = QColor(tk.get("down", "#2ed573"))

            profitable = bool(win.get("profitable"))
            rect = QRectF(cx - bar_w / 2, y0, bar_w, max(bar_h, 1.0))
            if profitable:
                painter.setPen(QPen(color, 1))
                painter.setBrush(QBrush(color))
            else:
                # 未达标：空心 + 斜纹，视觉上「失效」
                painter.setPen(QPen(color, 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect)

            # 柱顶夏普标注（M7.5：数据在 win["metrics"]["sharpe"]，与 _fold_sharpe 一致；
            # 原读 win["sharpe"] 顶层键 → 真实数据下恒为 None → 柱顶恒 +0.00 显示缺陷）
            _m = win.get("metrics") or {}
            sharpe = _m.get("sharpe")
            sharpe = float(sharpe) if sharpe is not None else 0.0
            label_color = QColor(tk.get("text", "#dcdcdc"))
            if sharpe < 0:
                label_color = QColor(tk.get("sub", "#8b93a7"))
            painter.setPen(label_color)
            painter.setFont(QFont("Microsoft YaHei", 7))
            sp_txt = f"{sharpe:+.2f}"
            painter.drawText(QRectF(cx - slot_w / 2, y0 - 14, slot_w, 13),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom,
                             sp_txt)
            # 折号标签
            painter.setPen(QColor(tk.get("sub", "#8b93a7")))
            painter.setFont(QFont("Microsoft YaHei", 7))
            painter.drawText(QRectF(cx - slot_w / 2, chart_bottom, slot_w, 14),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                             f"F{i + 1}")

        painter.end()

    def _draw_empty(self, painter: QPainter, tk: Dict[str, str], w: int, h: int) -> None:
        """空态 / 错误态占位文案。"""
        err = self._error()
        if err:
            text = f"Walk-Forward 不可用：{err}"
        else:
            text = "暂无 Walk-Forward 验证数据（先运行「一键增强进化」或「刷新建议」）"
        painter.setPen(QColor(tk.get("sub", "#8b93a7")))
        painter.setFont(QFont("Microsoft YaHei", 8))
        painter.drawText(QRectF(6, _TITLE_H, w - 12, h - _TITLE_H - 6),
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignHCenter,
                         text)

    # ------------------------------------------------------------------
    # 取值辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _fold_return(win: Dict[str, Any]) -> float:
        m = win.get("metrics") or {}
        try:
            return float(m.get("total_return", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _fold_sharpe(win: Dict[str, Any]) -> float:
        m = win.get("metrics") or {}
        try:
            return float(m.get("sharpe", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _summary_title(self) -> str:
        wf = self._wf or {}
        if wf.get("error"):
            return "Walk-Forward 折叠验证"
        folds = wf.get("folds", 0)
        completed = wf.get("completed", 0)
        win_rate = wf.get("win_rate", 0.0)
        avg_sharpe = wf.get("avg_sharpe", 0.0)
        avg_return = wf.get("avg_return", 0.0)
        return (
            f"Walk-Forward 折叠验证  {completed}/{folds} 折完成"
            f"  达标率 {float(win_rate) * 100:.0f}%"
            f"  平均夏普 {float(avg_sharpe):+.2f}"
            f"  平均收益 {float(avg_return) * 100:.2f}%"
        )
