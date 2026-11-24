"""R6 绩效归因对话框。

由回测中心历史表的「📊 详情」按钮触发。基于 ``BacktestStore.get_history_detail``
取回的 trades/equity_curve，渲染三块：
    1. 顶部摘要卡（品种/代数/收益/回撤/胜率/夏普等关键指标）；
    2. 月度收益柱状图（净收益，正绿负红，按月聚合）；
    3. 分笔成交表 + 持仓时长直方图（QSplitter 左右布局）。

零外部依赖：柱状图/直方图复用 ``chart_widget.PriceChart``（QPainter 渲染），
分笔表用 QTableWidget；offscreen 可跑。
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Dict, List, Optional, Sequence, Tuple

from PyQt6.QtCore import Qt, QSize, QEvent
from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QFrame,
    QTableWidgetItem,
    QHeaderView,
    QSplitter,
    QWidget,

)

from .chart_widget import PriceChart
from .states import DataGrid  # M4-08：统一表格能力（排序 / 右键菜单 / 列显隐 / 空态）
from .widgets import pal

_FONT = None  # 延迟初始化，使用系统字体


def _get_font() -> str:
    """返回优先使用的字体名称。"""
    global _FONT
    if _FONT is not None:
        return _FONT
    import sys

    if sys.platform == "win32":
        _FONT = "Microsoft YaHei"
    elif sys.platform == "darwin":
        _FONT = "PingFang SC"
    else:
        _FONT = "Noto Sans CJK SC"
    return _FONT


def _fmt_pct(v) -> str:
    """百分比格式：None/NaN → '—'，否则 '±X.XX%'。"""
    if v is None or not isinstance(v, (int, float)) or math.isnan(float(v)):
        return "—"
    return f"{float(v) * 100:+.2f}%"


def _fmt_num(v, digits: int = 2) -> str:
    """处理fmtnum。

    参数:
        v
        digits: int

    返回:
        str"""
    if v is None or not isinstance(v, (int, float)) or math.isnan(float(v)):
        return "—"
    return f"{float(v):,.{digits}f}"


def _pair_round_trips(trades: Sequence[dict]) -> List[dict]:
    """把一连串 Trade（OPEN/CLOSE）配对成回合，统计持仓时长与盈亏。

    按 symbol + 开仓时间配对：每次 OPEN 类开始一个新回合，遇到 CLOSE 类收尾。
    跳过平今/平昨细节——简化为「回合=开仓 + 任意平仓」。
    """
    open_pos: Dict[Tuple[str, str], dict] = {}
    rounds: List[dict] = []
    for t in trades:
        offset = str(t.get("offset", "")).lower()
        direction = str(t.get("direction", "")).lower()
        sym = t.get("symbol", "")
        tdt_raw = t.get("datetime", "")
        if not tdt_raw:
            continue
        try:
            tdt = dt.datetime.fromisoformat(str(tdt_raw))
        except Exception:  # noqa: BLE001
            continue
        key = (sym, "long" if "long" in direction else "short" if "short" in direction else "flat")
        if "open" in offset and "close" not in offset:
            # 新开仓
            open_pos.setdefault(
                key,
                {
                    "side": key[1],
                    "qty": 0,
                    "open_dt": tdt,
                    "open_price": 0.0,
                    "commission_open": 0.0,
                },
            )
            p = open_pos[key]
            p["qty"] = int(t.get("quantity", 0))
            p["open_price"] = float(t.get("price", 0.0))
            p["commission_open"] += float(t.get("commission", 0.0))
            p["open_dt"] = tdt
        elif "close" in offset:
            p = open_pos.pop(key, None)
            if p is None:
                continue
            pnl = float(t.get("pnl", 0.0))
            comm_close = float(t.get("commission", 0.0))
            hold_seconds = max(0.0, (tdt - p["open_dt"]).total_seconds())
            rounds.append(
                {
                    "symbol": sym,
                    "side": p["side"],
                    "qty": p["qty"],
                    "open_dt": p["open_dt"],
                    "close_dt": tdt,
                    "hold_hours": hold_seconds / 3600.0,
                    "pnl": pnl - comm_close,  # 净盈亏（开仓佣金已在 pnl 里扣过一次，按惯例不再扣）
                    "commission": p["commission_open"] + comm_close,
                }
            )
    return rounds


def _monthly_returns(rounds: Sequence[dict]) -> List[Tuple[str, float]]:
    """按 close_dt 的 (YYYY-MM) 聚合 pnl，返回 [(ym, pnl), ...] 倒序前 24 个月。"""
    buckets: Dict[str, float] = {}
    for r in rounds:
        ym = r["close_dt"].strftime("%Y-%m")
        buckets[ym] = buckets.get(ym, 0.0) + r["pnl"]
    items = sorted(buckets.items(), key=lambda kv: kv[0], reverse=True)
    return items[:24][::-1]  # 旧→新，方便画图


def _hold_buckets(rounds: Sequence[dict]) -> List[Tuple[str, int, float]]:
    """把持仓时长按 1/4/24/72/168h 分桶，统计盈亏总和（用于直方图颜色）。"""
    edges = [(0, 4), (4, 24), (24, 72), (72, 168), (168, 24 * 365)]
    labels = ["<4h", "4-24h", "1-3d", "3-7d", ">7d"]
    counts = [0] * len(labels)
    pnl_sum = [0.0] * len(labels)
    for r in rounds:
        h = r["hold_hours"]
        for i, (lo, hi) in enumerate(edges):
            if lo <= h < hi:
                counts[i] += 1
                pnl_sum[i] += r["pnl"]
                break
        else:
            # 超过 1 年
            counts[-1] += 1
            pnl_sum[-1] += r["pnl"]
    return [(labels[i], counts[i], pnl_sum[i]) for i in range(len(labels))]


class _SummaryCard(QFrame):
    """顶部关键指标卡：等宽排列 6 个标签。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        """初始化相关对象。

        参数:
            parent: Optional[QWidget]"""
        super().__init__(parent)
        self.setObjectName("AttributionSummaryCard")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(18)
        self._cells: Dict[str, QLabel] = {}
        self._titles: Dict[str, QLabel] = {}
        self._style_static()
        for key in ("symbol", "gen", "return", "drawdown", "winrate", "sharpe", "trades"):
            box = QVBoxLayout()
            box.setSpacing(0)
            title = QLabel(
                {
                    "symbol": "品种",
                    "gen": "代数",
                    "return": "总收益",
                    "drawdown": "最大回撤",
                    "winrate": "胜率",
                    "sharpe": "夏普",
                    "trades": "成交数",
                }[key]
            )
            title.setFont(QFont(_get_font(), 9))
            val = QLabel("—")
            val.setFont(QFont(_get_font(), 12, QFont.Weight.Bold))
            box.addWidget(title)
            box.addWidget(val)
            layout.addLayout(box)
            self._cells[key] = val
            self._titles[key] = title
        layout.addStretch(1)

    def set_metric(self, key: str, text: str, color: str | None = None) -> None:
        """设置metric（数值 + 指定色）。

        参数:
            key: str
            text: str
            color: Optional[str]（未指定回落主题文本色，适配浅色主题）"""
        if key not in self._cells:
            return
        val = self._cells[key]
        val.setText(text)
        # 记录用户指定色，切主题时保留；未指定则回落主题文本色（M4-05②）
        val.setProperty("_user_color", color or None)
        # Use palette for text color
        palette = val.palette()
        palette.setColor(QPalette.ColorRole.WindowText, QColor(color or pal()["text"]))
        val.setPalette(palette)

    def set_theme(self, t: str) -> None:
        """M4-05②：摘要卡随主题重着色（消除构造期固定 dark 色不刷新缺陷）。

        参数:
            t: str"""
        self._style_static()

    def _style_static(self) -> None:
        """重绘摘要卡主题色：卡片背景/边框 + 标题 + 数值（未指定色回落主题文本色）。"""
        p = pal()
        self.setStyleSheet(
            f"QFrame#AttributionSummaryCard {{ background: {p['card']};"
            f" border: 1px solid {p['border']}; border-radius: 8px; }}"
        )
        for key, val in self._cells.items():
            user_color = val.property("_user_color")
            # Use palette for text color
            palette = val.palette()
            palette.setColor(QPalette.ColorRole.WindowText, QColor(user_color or p["text"]))
            val.setPalette(palette)
            # Use palette for title text color
            title_palette = self._titles[key].palette()
            title_palette.setColor(QPalette.ColorRole.WindowText, QColor(p["sub"]))
            self._titles[key].setPalette(title_palette)


class AttributionDialog(QDialog):
    """回测历史详情对话框（R6）。

    用法：``AttributionDialog(detail_record, parent).exec()``。
    ``detail_record`` 来自 ``BacktestStore.get_history_detail(id)``。
    """

    def __init__(self, detail: dict, parent: Optional[QWidget] = None) -> None:
        """初始化相关对象。

        参数:
            detail: dict
            parent: Optional[QWidget]"""
        super().__init__(parent)
        self._detail = detail
        self.setWindowTitle("回测详情 · 绩效归因")
        self.resize(960, 640)
        self.setMinimumSize(QSize(820, 540))
        # M4-05②：对话框配色改由 pal() 单一事实来源（随主题刷新，不再写死 dark）
        self._style_dialog()

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 摘要卡
        self._summary = _SummaryCard(self)
        root.addWidget(self._summary)
        self._fill_summary(detail)

        # 第 8 期：老记录（trace_status=legacy_missing）无指纹，明确告知无法追溯来源/种子
        # 2026-11-09 修复：原 import 旧名 THEME（已在 Phase 5 重构中移除，
        # 主题化改为 design_tokens(theme) 函数）。这里用默认 "dark" 传递
        # 给 status_qss——该函数本身 theme 参数默认值就是 "dark"，对齐一致。
        if str(detail.get("trace_status") or "") == "legacy_missing":
            from .design_system import status_qss

            note = QLabel(detail.get("trace_note") or "老记录无指纹（无法追溯数据来源/种子）")
            note.setWordWrap(True)
            note.setStyleSheet(status_qss("warning", "dark", extra="padding:4px 6px;"))
            root.addWidget(note)

        # Splitter：左月度柱状 + 持仓直方图；右分笔表
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # 左侧：两个图表纵向堆叠
        charts_box = QWidget(splitter)
        charts_layout = QVBoxLayout(charts_box)
        charts_layout.setContentsMargins(0, 0, 0, 0)
        charts_layout.setSpacing(8)
        self._month_chart = PriceChart(charts_box)
        self._month_chart.set_minimum_height = lambda h: None  # noop, avoid attr error
        self._month_chart.setMinimumHeight(220)
        self._hold_chart = PriceChart(charts_box)
        self._hold_chart.setMinimumHeight(180)
        charts_layout.addWidget(self._month_chart, 3)
        charts_layout.addWidget(self._hold_chart, 2)

        # 右侧：分笔表（M4-08：改用 DataGrid，自带行号隐藏/隔行色/空态/排序/右键导出）
        self._trade_tbl = DataGrid(
            0, 7, splitter, empty_title="暂无成交明细", empty_subtitle="该策略在此区间无平仓记录"
        )
        self._trade_tbl.setHorizontalHeaderLabels(
            ["开仓时间", "平仓时间", "方向", "手数", "持仓时长", "盈亏(元)", "手续费"]
        )
        self._trade_tbl.setShowGrid(False)
        h = self._trade_tbl.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        splitter.addWidget(charts_box)
        splitter.addWidget(self._trade_tbl)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 4)
        splitter.setSizes([360, 480])

        self._populate(detail)

    def _style_dialog(self) -> None:
        """M4-05②：对话框级 QSS 由 pal() 派生（随主题刷新，不写死 dark）。"""
        p = pal()
        self.setStyleSheet(
            f"QDialog {{ background: {p['bg']}; color: {p['text']}; }}"
            f" QHeaderView::section {{ background: {p['panel']}; color: {p['text']};"
            " padding: 6px; border: 0px; }"
            f" QTableWidget {{ background: {p['card']}; gridline-color: {p['border']};"
            f" alternate-background-color: {p['row_alt']}; }}"
        )

    def set_theme(self, t: str) -> None:
        """M4-05②：全量接管对话框主题刷新（卡片 + 图表 + 对话框 QSS）。

        参数:
            t: str"""
        self._style_dialog()
        self._summary.set_theme(t)
        # M4-08：分笔表随主题刷新（DataGrid 自带隔行底色/选中色）
        self._trade_tbl.set_theme(t)
        for ch in ("_month_chart", "_hold_chart"):
            c = getattr(self, ch, None)
            if c is not None and hasattr(c, "set_theme"):
                c.set_theme(t)

    # ------------------------------------------------------------------
    def _fill_summary(self, d: dict) -> None:
        """处理fillsummary。

        参数:
            d: dict"""
        m = d.get("metrics") or {}
        sym = d.get("symbol", "—")
        gen = d.get("generation", "—")
        if isinstance(gen, int) and gen < 0:
            gen_text = "手动"
        else:
            gen_text = f"#{gen}"
        ret = m.get("total_return")
        # C5 中国惯例：正收益=红、负收益=绿、无数据=正文色（原为美式反向配色）
        _p = pal()
        ret_color = (
            _p["up"]
            if (isinstance(ret, (int, float)) and ret > 0)
            else _p["down"] if (isinstance(ret, (int, float)) and ret < 0) else _p["text"]
        )
        dd = m.get("max_drawdown")
        wr = m.get("win_rate")
        sh = m.get("sharpe")
        trades_n = m.get("num_closing_trades")
        self._summary.set_metric("symbol", f"{sym}")
        self._summary.set_metric("gen", gen_text)
        self._summary.set_metric("return", _fmt_pct(ret), ret_color)
        self._summary.set_metric("drawdown", _fmt_pct(dd))
        self._summary.set_metric("winrate", _fmt_pct(wr))
        self._summary.set_metric("sharpe", _fmt_num(sh))
        self._summary.set_metric("trades", f"{int(trades_n) if trades_n else 0}")

    # ------------------------------------------------------------------
    def _populate(self, d: dict) -> None:
        """处理populate。

        参数:
            d: dict"""
        trades = d.get("trades") or []
        rounds = _pair_round_trips(trades)
        p = pal()  # 图表涨跌/零轴色随主题（浅色下可读）

        # 月度柱状
        monthly = _monthly_returns(rounds)
        if monthly:
            xs = list(range(len(monthly)))
            ys = [v for _, v in monthly]
            # 颜色随正负
            series = [
                {
                    "name": "月度净收益",
                    "x": xs,
                    "y": ys,
                    "color": p["up"] if sum(ys) >= 0 else p["down"],
                    "width": 2.0,
                }
            ]
            # 叠加零轴折线便于读数
            series.append(
                {
                    "name": "0",
                    "x": xs,
                    "y": [0.0] * len(xs),
                    "color": p["sub"],
                    "width": 1.0,
                    "dashed": True,
                }
            )
            x_ticks = [(i, ym) for i, (ym, _) in enumerate(monthly)]
            self._month_chart.set_data(
                series=series, x_ticks=x_ticks, title=f"月度净收益（元） · 共 {len(monthly)} 月"
            )
        else:
            self._month_chart.set_data(title="月度净收益（无成交数据）")

        # 持仓时长直方图（颜色按累计盈亏着色）
        buckets = _hold_buckets(rounds)
        if any(c for _, c, _ in buckets):
            xs = list(range(len(buckets)))
            ys = [c for _, c, _ in buckets]
            pnl = [pnl_v for _, _, pnl_v in buckets]
            colors = [p["up"] if v > 0 else p["down"] if v < 0 else p["sub"] for v in pnl]
            self._hold_chart.set_data(
                series=[{"name": "回合数", "x": xs, "y": ys, "color": colors[0], "width": 2.0}],
                x_ticks=[(i, label) for i, (label, _, _) in enumerate(buckets)],
                title="持仓时长分布（5 桶）",
            )
        else:
            self._hold_chart.set_data(title="持仓时长分布（无成交数据）")

        # 分笔表（阶段 3 性能：批量更新，2000+ 笔不再逐格触发重绘）
        rows = sorted(rounds, key=lambda r: r["close_dt"], reverse=True)
        tbl = self._trade_tbl
        tbl.setUpdatesEnabled(False)
        tbl.blockSignals(True)
        try:
            tbl.setRowCount(len(rows))
            p_side = pal()
            p_pnl = pal()
            for r, rd in enumerate(rows):
                self._set_cell(r, 0, rd["open_dt"].strftime("%Y-%m-%d %H:%M"))
                self._set_cell(r, 1, rd["close_dt"].strftime("%Y-%m-%d %H:%M"))
                # C5 中国惯例：多=红、空=绿（原代码用美式反向配色，已纠正）
                side_color = p_side["up"] if rd["side"] == "long" else p_side["down"]
                side_lbl = QTableWidgetItem("多" if rd["side"] == "long" else "空")
                side_lbl.setForeground(QColor(side_color))
                tbl.setItem(r, 2, side_lbl)
                self._set_cell(r, 3, str(rd["qty"]))
                hold = rd["hold_hours"]
                if hold < 24:
                    hold_str = f"{hold:.1f} 小时"
                elif hold < 24 * 7:
                    hold_str = f"{hold / 24:.1f} 天"
                else:
                    hold_str = f"{hold / (24 * 30):.1f} 月"
                self._set_cell(r, 4, hold_str)
                pnl = rd["pnl"]
                # C5 中国惯例：盈利=红(up)、亏损=绿(down)、零=正文色
                pnl_color = QColor(
                    p_pnl["up"] if pnl > 0 else (p_pnl["down"] if pnl < 0 else p_pnl["text"])
                )
                pnl_item = QTableWidgetItem(_fmt_num(pnl, 0))
                pnl_item.setForeground(pnl_color)
                tbl.setItem(r, 5, pnl_item)
                self._set_cell(r, 6, _fmt_num(rd["commission"], 2))
        finally:
            tbl.blockSignals(False)
            tbl.setUpdatesEnabled(True)
            tbl.viewport().update()

    def _set_cell(self, row: int, col: int, text: str) -> None:
        """设置cell。

        参数:
            row: int
            col: int
            text: str"""
        item = QTableWidgetItem(text)
        item.setForeground(QColor(pal()["text"]))
        self._trade_tbl.setItem(row, col, item)

    def event(self, ev) -> bool:  # noqa: N802
        """析构事件拦截：清空残留 pending 事件，阻断 qFatal(0xC0000409).

        修复 qFatal(0xC0000409)：对话框析构时事件队列中残留的 pending 事件
        （Timer / LayoutRequest / Polish / Show / MetaCall 等）在本对象析构后仍被
        processEvents 处理 → 访问已析构 C++ 对象 → use-after-free → Qt 堆损坏 →
        qFatal(0xC0000409)。removePostedEvents(None, 0) 清空全部接收者、全部类型
        的 pending 事件；当前正在处理的 DeferredDelete 已从队列取出，不受影响。
        """
        if ev.type() == QEvent.Type.DeferredDelete:
            try:
                from PyQt6.QtCore import QCoreApplication

                QCoreApplication.removePostedEvents(None, 0)
            except Exception:  # noqa: BLE001
                pass
        return super().event(ev)
