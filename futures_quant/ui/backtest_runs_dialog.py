"""回测运行历史 / 复跑校验 / 参数网格 三个弹窗（第 8 期 GUI 体验升级）。

设计约束：
    - **只做 UI 接线**，内核属第 3 期范围且已冻结，本模块只调用现有 API；
    - 运行历史只读 `BacktestStore.recent_runs / count_runs / db_stats`；
    - 复跑校验调用 `runner.replay_run`（7 项逐项比对），`is_stale=1` 的记录
      只展示审计信息，**绝不显示为“通过”**；
    - 参数网格调用 `sweep.expand_grid + sweep.run_sweep`，必须后台线程 +
      进度 + 取消；界面只渲染摘要与 Top-N，不在 UI 线程遍历完整结果。

失败一律显式：每个弹窗都有常驻状态条，错误写明“哪一步失败 + 怎么处理”，
不吞异常、不静默。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidgetItem,
    QHeaderView,
    QPlainTextEdit,
    QSpinBox,
    QFileDialog,
    QProgressBar,
    QAbstractItemView,
)

from .design_system import status_qss, status_color
from .states import DataGrid
from .widgets import prepare_table

logger = logging.getLogger(__name__)

#: 复跑校验 7 项的界面名称（与 runner.replay_run 的 name 一一对应）
CHECK_LABELS: Dict[str, str] = {
    "params_hash": "参数快照哈希",
    "data_fingerprint": "数据指纹（行情窗口）",
    "run_id": "运行 ID",
    "result_hash": "结果哈希",
    "trades_digest": "逐笔成交摘要",
    "equity_digest": "资金曲线摘要",
    "metrics": "KPI 全量比对",
}

#: 页面策略类名 → 策略注册表键（只有已注册的单腿策略支持参数网格）
REGISTRY_KEYS: Dict[str, str] = {
    "TrendFollowing": "trend_following",
    "Breakout": "breakout",
    "Grid": "grid",
    "Martingale": "martingale",
    "MeanReversion": "mean_reversion",
}

#: 参数网格的“一键示例”（空网格时填进去，降低首次使用门槛）
GRID_PRESETS: Dict[str, str] = {
    "TrendFollowing": "fast=5,10,20\nslow=30,60,90",
    "Breakout": "period=10,20,30",
    "Grid": "grid_step=10,20,30",
    "Martingale": "multiplier=1,2,3",
    "MeanReversion": "period=10,20,30\nnum_std=1.5,2.0,2.5",
}


# ---------------------------------------------------------------------------
# 纯函数（便于单测，不依赖 Qt 控件）
# ---------------------------------------------------------------------------
def registry_key(cls_name: Any) -> Optional[str]:
    """策略类名 → 注册表键；套利策略等未注册策略返回 None。"""
    return REGISTRY_KEYS.get(str(cls_name or ""))


def grid_preset(cls_name: Any) -> str:
    """返回该策略的参数网格示例文本（未注册策略返回空串）。"""
    return GRID_PRESETS.get(str(cls_name or ""), "")


def parse_grid_text(text: str) -> Dict[str, List[Any]]:
    """解析参数网格文本：每行 ``key=v1, v2, ...``（也接受 ``key: v1, v2``）。

    规则：
        - 空行与 ``#`` 注释行忽略；
        - 值支持 int / float，其余按字符串（如方向 ``long``）；
        - 同一 key 重复出现直接报错（避免静默覆盖）。

    异常:
        ValueError: 行格式错误、空值、重复 key（附带行号，便于用户定位）。
    """
    grid: Dict[str, List[Any]] = {}
    for lineno, raw in enumerate(str(text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(.+)$", line)
        if not m:
            raise ValueError(f"第 {lineno} 行格式错误：应为 key=v1, v2（收到 {line!r}）")
        key, values_raw = m.group(1), m.group(2)
        if key in grid:
            raise ValueError(f"第 {lineno} 行参数 {key!r} 重复出现")
        values = [v.strip() for v in values_raw.split(",") if v.strip()]
        if not values:
            raise ValueError(f"第 {lineno} 行参数 {key!r} 没有候选值")
        grid[key] = [_to_number(v) for v in values]
    if not grid:
        raise ValueError("参数网格为空：请至少写一行，如 fast=5, 10, 20")
    return grid


def _to_number(v: str) -> Any:
    """候选值转换：整数 → int，浮点 → float，其余原样返回字符串。"""
    try:
        if re.fullmatch(r"[+-]?\d+", v):
            return int(v)
        return float(v)
    except ValueError:
        return v


def run_status_text(rec: Dict[str, Any]) -> str:
    """运行历史“状态”列文案（优先级：参数口径变更 > 老记录无指纹 > 完整）。"""
    rec = rec or {}
    if int(rec.get("is_stale") or 0) == 1:
        return "参数口径已变更，仅审计用途"
    if not rec.get("data_fingerprint"):
        return "老记录无指纹（无法追溯数据来源/种子）"
    return "追溯完整"


def replay_conclusion(report: Dict[str, Any], stale: bool) -> Tuple[str, str]:
    """复跑校验结论：(文案, 语义色类型)。

    ``stale=True`` 时即便 7 项都碰巧一致，也**只作审计**，不给出“通过”。
    """
    report = report or {}
    if stale:
        return ("仅审计：参数口径已变更，仅审计用途（不作为一致性通过）", "warning")
    checks = report.get("checks") or []
    bad = [CHECK_LABELS.get(c.get("name"), str(c.get("name"))) for c in checks if not c.get("ok")]
    if not checks:
        return ("未得到校验项：复跑未产生结果", "warning")
    if report.get("ok") and not bad:
        return (f"✅ {len(checks)} 项全部一致", "success")
    return (f"❌ {len(bad)} 项不一致：{'、'.join(bad)}", "danger")


def _fmt_cell(v: Any, max_len: int = 60) -> str:
    """表格单元文本：None/空 → “—”，长哈希截断但保留首尾可辨识片段。"""
    if v is None or v == "":
        return "—"
    s = str(v)
    if len(s) <= max_len:
        return s
    return f"{s[:26]}…{s[-8:]}"


# ---------------------------------------------------------------------------
# 运行历史
# ---------------------------------------------------------------------------
class RunHistoryDialog(QDialog):
    """运行历史（只读列表）：导出所选 / 复跑校验所选。"""

    def __init__(self, parent=None, store: Any = None, theme: str = "dark") -> None:
        super().__init__(parent)
        self._store = store
        self._theme = theme
        self._rows: List[Dict[str, Any]] = []
        self.setWindowTitle("回测运行历史")
        self.resize(1120, 640)
        self._build()
        self._load()

    # ------------------------------------------------------------------
    def _resolve_store(self) -> Any:
        """延迟获取存储单例；失败返回 None 并由状态条说明。"""
        if self._store is not None:
            return self._store
        try:
            from ..storage.backtest_store import get_backtest_store

            self._store = get_backtest_store()
            return self._store
        except Exception as e:  # noqa: BLE001
            logger.exception("打开回测历史库失败")
            self._set_status(
                f"❌ 无法打开回测历史库：{e}（请检查 data/ 目录写权限后重试）", "danger"
            )
            return None

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        self.title_lbl = QLabel("回测运行历史（来源：backtest_runs 新表）")
        self.title_lbl.setStyleSheet(status_qss("info", self._theme, size="font_h3", weight="bold"))
        root.addWidget(self.title_lbl)

        hint = QLabel(
            "只读列表。「参数口径已变更，仅审计用途」的记录**不能当作结果通过**；"
            "「老记录无指纹」的记录无法追溯数据来源/种子。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(status_qss("weak", self._theme, size="font_caption"))
        root.addWidget(hint)

        self.tbl = DataGrid(0, 8, empty_title="暂无运行记录", sortable=True)
        self.tbl.setHorizontalHeaderLabels(
            ["时间", "run_id", "品种", "周期", "策略", "参数指纹", "数据指纹", "状态"]
        )
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setStretchLastSection(True)
        self.tbl.itemSelectionChanged.connect(self._sync_buttons)
        root.addWidget(self.tbl, 1)

        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        root.addWidget(self.status_lbl)

        row = QHBoxLayout()
        self.refresh_btn = QPushButton("🔄 刷新")
        self.refresh_btn.setObjectName("secondary")
        self.refresh_btn.clicked.connect(self._load)
        self.export_btn = QPushButton("📤 导出所选")
        self.export_btn.setObjectName("secondary")
        self.export_btn.setEnabled(False)
        self.export_btn.setToolTip("导出所选运行记录的 CSV/JSON（含参数快照与数据指纹）")
        self.export_btn.clicked.connect(self._export_selected)
        self.replay_btn = QPushButton("🔁 复跑校验所选")
        self.replay_btn.setObjectName("secondary")
        self.replay_btn.setEnabled(False)
        self.replay_btn.setToolTip("按 run_id 复跑并逐项比对 7 项指纹；不一致会写明哪一项")
        self.replay_btn.clicked.connect(self._replay_selected)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("secondary")
        close_btn.clicked.connect(self.accept)
        row.addWidget(self.refresh_btn)
        row.addWidget(self.export_btn)
        row.addWidget(self.replay_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        root.addLayout(row)

    # ------------------------------------------------------------------
    def _set_status(self, text: str, kind: str = "sub") -> None:
        """常驻状态条：所有失败都在这里写明原因与下一步。"""
        self.status_lbl.setText(text)
        self.status_lbl.setStyleSheet(status_qss(kind, self._theme, extra="padding:4px 6px;"))

    def _load(self) -> None:
        """读取最近 200 条运行记录 + 全库计数。"""
        store = self._resolve_store()
        if store is None:
            return
        try:
            self._rows = list(store.recent_runs(limit=200))
            total = int(store.count_runs())
            stats = store.db_stats() or {}
            run_rows = stats.get("run_rows", total)
        except Exception as e:  # noqa: BLE001
            logger.exception("读取回测历史失败")
            self._rows = []
            self._set_status(f"❌ 读取回测历史失败：{e}（可点「刷新」重试）", "danger")
            self.export_btn.setEnabled(False)
            self.replay_btn.setEnabled(False)
            self.tbl.setRowCount(0)
            return

        self.title_lbl.setText(
            f"回测运行历史 · 本表显示最近 {len(self._rows)} 条 / 库内共 {run_rows} 条"
            f"（count_runs={total}）"
        )
        self.tbl.setRowCount(len(self._rows))
        for r, rec in enumerate(self._rows):
            values = [
                _fmt_cell(rec.get("created_at"), 30),
                _fmt_cell(rec.get("run_id"), 30),
                _fmt_cell(rec.get("symbol"), 24),
                _fmt_cell(rec.get("period"), 12),
                _fmt_cell(rec.get("strategy_name"), 24),
                _fmt_cell(rec.get("params_hash"), 20),
                _fmt_cell(rec.get("data_fingerprint"), 20),
                run_status_text(rec),
            ]
            for c, text in enumerate(values):
                item = QTableWidgetItem(text)
                if c == 7:
                    kind = (
                        "warning"
                        if int(rec.get("is_stale") or 0) == 1
                        else "sub" if not rec.get("data_fingerprint") else "success"
                    )
                    item.setForeground(QColor(status_color(kind, self._theme)))
                self.tbl.setItem(r, c, item)
        prepare_table(self.tbl)
        for c in range(8):
            self.tbl.horizontalHeader().setSectionResizeMode(
                c,
                (
                    QHeaderView.ResizeMode.Stretch
                    if c == 7
                    else QHeaderView.ResizeMode.ResizeToContents
                ),
            )

        if not self._rows:
            self._set_status(
                "暂无运行记录：先在本页跑一次回测（或回测中心手动回测），成功落库后才会出现记录。",
                "sub",
            )
        else:
            self._set_status(f"已加载 {len(self._rows)} 条记录", "sub")
        self._sync_buttons()

    def _selected_rec(self) -> Optional[Dict[str, Any]]:
        """返回当前选中行的记录；未选中返回 None。"""
        idx = self.tbl.currentRow()
        if 0 <= idx < len(self._rows):
            return self._rows[idx]
        return None

    def _sync_buttons(self) -> None:
        """选中行后才允许导出/复跑。"""
        has = self._selected_rec() is not None
        self.export_btn.setEnabled(has)
        self.replay_btn.setEnabled(has)

    # ------------------------------------------------------------------
    def _export_selected(self) -> None:
        """导出所选运行记录（export_stored_run，4 个文件）。"""
        rec = self._selected_rec()
        if rec is None:
            self._set_status("请先选中一行再导出", "warning")
            return
        store = self._resolve_store()
        if store is None:
            return
        outdir = QFileDialog.getExistingDirectory(self, "选择导出目录", "")
        if not outdir:
            return
        try:
            from ..backtest.export import export_stored_run

            paths = export_stored_run(store, str(rec.get("run_id")), outdir)
        except Exception as e:  # noqa: BLE001
            logger.exception("导出运行记录失败：run_id=%s", rec.get("run_id"))
            self._set_status(f"❌ 导出失败：{e}（请检查目录写权限；老记录可能缺少快照）", "danger")
            return
        self._set_status(f"✅ 已导出 {len(paths)} 个文件到 {outdir}", "success")

    def _replay_selected(self) -> None:
        """打开复跑校验弹窗（后台线程执行，逐项展示 7 项）。"""
        rec = self._selected_rec()
        if rec is None:
            self._set_status("请先选中一行再复跑校验", "warning")
            return
        store = self._resolve_store()
        if store is None:
            return
        page = self.parent()
        dlg = ReplayCheckDialog(
            page=page,
            run_id=str(rec.get("run_id")),
            rec=rec,
            store=store,
            theme=self._theme,
            parent=self,
        )
        dlg.exec()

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


# ---------------------------------------------------------------------------
# 复跑校验
# ---------------------------------------------------------------------------
class ReplayCheckDialog(QDialog):
    """7 项逐项复跑校验；stale 记录只做审计。"""

    def __init__(
        self,
        page: Any,
        run_id: str,
        rec: Dict[str, Any],
        store: Any = None,
        theme: str = "dark",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._page = page
        self._run_id = run_id
        self._rec = rec or {}
        self._store = store
        self._theme = theme
        self._worker = None
        self.setWindowTitle(f"复跑校验 · {run_id}")
        self.resize(960, 560)
        self._build()
        self._start()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        head = QLabel(f"run_id：{self._run_id}")
        head.setStyleSheet(status_qss("info", self._theme, size="font_h3", weight="bold"))
        root.addWidget(head)

        self.banner = QLabel("")
        self.banner.setWordWrap(True)
        if int(self._rec.get("is_stale") or 0) == 1:
            self.banner.setText(
                "⚠️ 参数口径已变更，仅审计用途：该记录写入后回测参数定义发生变化，"
                "复跑结果**不能作为一致性通过**。"
            )
            self.banner.setStyleSheet(status_qss("warning", self._theme, extra="padding:4px 6px;"))
        else:
            self.banner.hide()
        root.addWidget(self.banner)

        self.tbl = DataGrid(len(CHECK_LABELS), 4, sortable=True)
        self.tbl.setHorizontalHeaderLabels(["校验项", "结论", "期望值（落库）", "实际值（复跑）"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setStretchLastSection(True)
        for r, (name, label) in enumerate(CHECK_LABELS.items()):
            self.tbl.setItem(r, 0, QTableWidgetItem(label))
            self.tbl.setItem(r, 1, QTableWidgetItem("校验中…"))
            self.tbl.setItem(r, 2, QTableWidgetItem("—"))
            self.tbl.setItem(r, 3, QTableWidgetItem("—"))
        prepare_table(self.tbl)
        self.tbl.setColumnWidth(0, 190)
        self.tbl.setColumnWidth(1, 90)
        root.addWidget(self.tbl, 1)

        self.conclusion = QLabel("正在复跑并逐项比对…")
        self.conclusion.setWordWrap(True)
        self.conclusion.setStyleSheet(status_qss("sub", self._theme, extra="padding:4px 6px;"))
        root.addWidget(self.conclusion)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)  # 不确定进度（复跑无细粒度进度回调）
        root.addWidget(self.progress)

        row = QHBoxLayout()
        self.retry_btn = QPushButton("🔁 重新校验")
        self.retry_btn.setObjectName("secondary")
        self.retry_btn.setEnabled(False)
        self.retry_btn.clicked.connect(self._start)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("secondary")
        close_btn.clicked.connect(self.accept)
        row.addWidget(self.retry_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        root.addLayout(row)

    # ------------------------------------------------------------------
    def _start(self) -> None:
        """后台复跑：绝不阻塞 UI 线程。"""
        page = self._page
        if page is None or not callable(getattr(page, "_run_worker", None)):
            self._finish_err("无法启动后台任务：页面未提供 _run_worker")
            return
        self.retry_btn.setEnabled(False)
        self.progress.show()
        self.conclusion.setText("正在复跑并逐项比对…")

        run_id, store = self._run_id, self._store

        def work():
            # 优先走服务层（统一 feed/配置）；服务未注册时回退到内核 replay_run
            try:
                from ..app.service_locator import request

                service = request("backtest_service")
                return service.replay(run_id, store=store, feed=getattr(page.mdm, "feed", None))
            except KeyError:
                from ..backtest.runner import replay_run

                return replay_run(store, run_id, page.mdm.feed)

        self._worker = page._run_worker(
            work,
            self._finish_ok,
            on_err=self._finish_err,
            on_interrupted=lambda: self._finish_err("复跑已取消（未产生校验结论）"),
        )

    def _finish_ok(self, report: Dict[str, Any]) -> None:
        """填充 7 项结果 + 结论；stale 记录永不给“通过”。"""
        report = report or {}
        checks = {c.get("name"): c for c in (report.get("checks") or [])}
        stale = int(self._rec.get("is_stale") or 0) == 1
        for r, name in enumerate(CHECK_LABELS.keys()):
            c = checks.get(name)
            if c is None:
                self.tbl.setItem(r, 1, QTableWidgetItem("未执行"))
                continue
            ok = bool(c.get("ok"))
            text = "✅ 一致" if ok else "❌ 不一致"
            item = QTableWidgetItem(text)
            item.setForeground(
                QColor(
                    status_color(
                        "warning" if stale else ("success" if ok else "danger"), self._theme
                    )
                )
            )
            self.tbl.setItem(r, 1, item)
            self.tbl.setItem(r, 2, QTableWidgetItem(_fmt_cell(c.get("expected"))))
            self.tbl.setItem(r, 3, QTableWidgetItem(_fmt_cell(c.get("actual"))))
        text, kind = replay_conclusion(report, stale)
        self.conclusion.setText(text)
        self.conclusion.setStyleSheet(status_qss(kind, self._theme, extra="padding:4px 6px;"))
        self.progress.hide()
        self.retry_btn.setEnabled(True)
        self._worker = None

    def _finish_err(self, msg: str) -> None:
        """失败文案必须说清“哪一步 + 怎么办”，不静默。"""
        logger.warning("复跑校验失败：run_id=%s msg=%s", self._run_id, msg)
        self.conclusion.setText(
            f"❌ 复跑失败：{msg}\n"
            "可行动建议：确认该记录对应的行情源仍可用（历史库指纹来自写入时的数据窗口）；"
            "老记录可能缺少 params_json 快照，无法复跑。"
        )
        self.conclusion.setStyleSheet(status_qss("danger", self._theme, extra="padding:4px 6px;"))
        self.progress.hide()
        self.retry_btn.setEnabled(True)
        self._worker = None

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


# ---------------------------------------------------------------------------
# 参数网格
# ---------------------------------------------------------------------------
class GridSweepDialog(QDialog):
    """参数网格扫描：expand_grid 展开 + run_sweep 后台执行，只渲染摘要与 Top-N。"""

    MAX_COMBOS = 300  # 组合上限：超过请用户缩小网格，避免误开几十分钟任务

    def __init__(self, page: Any, theme: str = "dark", parent=None) -> None:
        super().__init__(parent)
        self._page = page
        self._theme = theme
        self._worker = None
        self.setWindowTitle("参数网格扫描")
        self.resize(1000, 640)
        self._build()
        # 首次打开给一个可运行的示例（用户也可全部改掉）
        preset = grid_preset(getattr(page, "strat_cb", None) and page.strat_cb.currentData())
        if preset:
            self.grid_edit.setPlainText(preset)

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        title = QLabel("参数网格扫描（expand_grid → run_sweep）")
        title.setStyleSheet(status_qss("info", self._theme, size="font_h3", weight="bold"))
        root.addWidget(title)

        hint = QLabel(
            "每行一个参数：key=v1, v2, ...（例如 fast=5, 10, 20）。扫描在后台线程运行，"
            "界面只显示摘要与 Top-N，不会在 UI 线程遍历全部结果。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(status_qss("weak", self._theme, size="font_caption"))
        root.addWidget(hint)

        self.grid_edit = QPlainTextEdit()
        self.grid_edit.setPlaceholderText("fast=5, 10, 20\nslow=30, 60, 120")
        self.grid_edit.setFixedHeight(110)
        root.addWidget(self.grid_edit)

        opt_row = QHBoxLayout()
        opt_row.addWidget(QLabel("Top-N:"))
        self.topn_spin = QSpinBox()
        self.topn_spin.setRange(1, 20)
        self.topn_spin.setValue(5)
        opt_row.addWidget(self.topn_spin)
        self.preview_lbl = QLabel("")
        self.preview_lbl.setStyleSheet(status_qss("sub", self._theme))
        opt_row.addWidget(self.preview_lbl, 1)
        root.addLayout(opt_row)

        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        root.addWidget(self.status_lbl)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        self.summary_lbl = QLabel("尚未运行")
        self.summary_lbl.setWordWrap(True)
        self.summary_lbl.setStyleSheet(status_qss("sub", self._theme, extra="padding:4px 6px;"))
        root.addWidget(self.summary_lbl)

        self.tbl = DataGrid(0, 5, empty_title="暂无扫描结果", sortable=True)
        self.tbl.setHorizontalHeaderLabels(["排名", "参数", "夏普", "总收益", "最大回撤"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setStretchLastSection(True)
        root.addWidget(self.tbl, 1)

        row = QHBoxLayout()
        self.start_btn = QPushButton("🧪 开始扫描")
        self.start_btn.setObjectName("primary")
        self.start_btn.clicked.connect(self._start)
        self.cancel_btn = QPushButton("⏹ 取消")
        self.cancel_btn.setObjectName("secondary")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setToolTip("在下一个组合完成后停止；已完成的组合仍会汇总，不渲染半截 Top-N")
        self.cancel_btn.clicked.connect(self._cancel)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("secondary")
        close_btn.clicked.connect(self.reject)
        row.addWidget(self.start_btn)
        row.addWidget(self.cancel_btn)
        row.addStretch(1)
        row.addWidget(close_btn)
        root.addLayout(row)

        self.grid_edit.textChanged.connect(self._preview)
        self.topn_spin.valueChanged.connect(self._preview)
        self._preview()

    # ------------------------------------------------------------------
    def _set_status(self, text: str, kind: str = "sub") -> None:
        self.status_lbl.setText(text)
        self.status_lbl.setStyleSheet(status_qss(kind, self._theme, extra="padding:4px 6px;"))

    def _preview(self) -> None:
        """实时展开组合数（expand_grid 很轻，纯字典展开，可在 UI 线程做）。"""
        try:
            grid = parse_grid_text(self.grid_edit.toPlainText())
            from ..backtest.sweep import expand_grid

            n = len(expand_grid(grid, {}))
        except Exception as e:  # noqa: BLE001
            self.preview_lbl.setText(f"⚠️ {e}")
            self.preview_lbl.setStyleSheet(status_qss("warning", self._theme))
            return
        if n > self.MAX_COMBOS:
            self.preview_lbl.setText(f"⚠️ 将运行 {n} 个组合，超过上限 {self.MAX_COMBOS}：请缩小网格")
            self.preview_lbl.setStyleSheet(status_qss("warning", self._theme))
        else:
            self.preview_lbl.setText(f"将运行 {n} 个组合")
            self.preview_lbl.setStyleSheet(status_qss("sub", self._theme))

    # ------------------------------------------------------------------
    def _validated_inputs(self) -> Optional[Tuple[Any, Any, Any, Dict[str, List[Any]]]]:
        """前置校验 + 构造 (sym, start, end, grid)；不合格返回 None 并给可行动文案。"""
        page = self._page
        if page is None:
            self._set_status("❌ 无法获取页面上下文", "danger")
            return None
        cls_name = page.strat_cb.currentData()
        key = registry_key(cls_name)
        if key is None:
            self._set_status(
                f"❌ 当前策略「{page.strat_cb.currentText()}」未在策略注册表注册，"
                "参数网格仅支持：趋势跟踪 / 突破 / 网格 / 马丁 / 均值回归。"
                "请切回单腿策略后再扫描。",
                "danger",
            )
            return None
        val_err = page._validate_dates()
        if val_err:
            self._set_status(f"❌ 日期校验失败：{val_err}", "danger")
            return None
        try:
            grid = parse_grid_text(self.grid_edit.toPlainText())
        except ValueError as e:
            self._set_status(f"❌ 网格格式错误：{e}", "danger")
            return None
        try:
            from ..backtest.sweep import expand_grid

            n = len(expand_grid(grid, {}))
        except Exception as e:  # noqa: BLE001
            logger.exception("expand_grid 失败")
            self._set_status(f"❌ 网格展开失败：{e}", "danger")
            return None
        if n > self.MAX_COMBOS:
            self._set_status(
                f"❌ 组合数 {n} 超过上限 {self.MAX_COMBOS}：请减少候选值或分批扫描。", "danger"
            )
            return None
        sym = page.sym_cb.currentData()
        start, end = page._dates_str()
        return sym, start, end, grid

    def _build_config(self, sym: str, key: str, start: str, end: str, params: Dict[str, Any]):
        """构造基础配置：优先服务层 build_config，未注册时用 run_config 直连。"""
        page = self._page
        use_dom_roll = bool(page.dom_roll_chk.isChecked())
        try:
            from ..app.service_locator import request

            service = request("backtest_service")
            return service.build_config(
                sym,
                start,
                end,
                page.per_cb.currentData(),
                warmup=60,
                strategy_name=key,
                strategy_params=params,
                use_dominant_roll=use_dom_roll,
            )
        except KeyError:
            from ..config.settings import Config
            from ..backtest.run_config import BacktestConfig

            return BacktestConfig.from_settings(
                Config(),
                symbol=sym,
                start=start,
                end=end,
                period=page.per_cb.currentData(),
                warmup=60,
                strategy_name=key,
                strategy_params=params,
                enable_dominant_roll=use_dom_roll,
            )

    def _start(self) -> None:
        """开始扫描：后台线程 + 进度 + 取消；UI 只渲染摘要与 Top-N。"""
        if self._worker is not None:
            return
        inputs = self._validated_inputs()
        if inputs is None:
            return
        sym, start, end, grid = inputs
        page = self._page
        key = registry_key(page.strat_cb.currentData())
        params = page._collect_params()
        # 网格里的 key 由组合覆盖；其余页面参数作为固定值，避免互相覆盖
        fixed = {k: v for k, v in params.items() if k not in grid}
        try:
            cfg = self._build_config(sym, key, start, end, params)
        except Exception as e:  # noqa: BLE001
            logger.exception("构造网格基础配置失败")
            self._set_status(f"❌ 构造回测配置失败：{e}（请检查策略参数与日期后重试）", "danger")
            return

        topn = int(self.topn_spin.value())
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress.setValue(0)
        self.tbl.setRowCount(0)
        self.summary_lbl.setText("扫描中…")
        self._set_status("正在后台扫描：可随时取消", "sub")

        def work(worker):
            from ..backtest.sweep import SweepLimits, run_sweep

            def on_progress(done: int, total: int, _last: Dict[str, Any]) -> None:
                pct = int(done * 100 / max(1, total))
                worker.emit_progress(pct, f"{done}/{total} 组合已完成")

            return run_sweep(
                page.mdm.feed,
                cfg,
                grid,
                fixed_params=fixed,
                limits=SweepLimits(top_k=topn, max_summaries_in_memory=2000),
                should_abort=worker.isInterruptionRequested,
                on_progress=on_progress,
            )

        self._worker = page._run_worker(
            work,
            self._finish_ok,
            on_err=self._finish_err,
            on_progress=self._on_progress,
            on_interrupted=self._finish_cancelled,
        )

    def _on_progress(self, pct: int, text: str) -> None:
        """后台扫描进度回调（绑定本对话框对象，确保由 Qt 排队到主线程执行）。"""
        self.progress.setValue(int(pct))
        if text:
            self._set_status(text, "sub")

    def _cancel(self) -> None:
        """协作式取消：不杀线程，交给内核 should_abort 检查点。"""
        if self._worker is None:
            return
        self._worker.requestInterruption()
        self.cancel_btn.setEnabled(False)
        self._set_status("已请求取消：将在下一个组合完成后停止", "warning")

    # ------------------------------------------------------------------
    def _finish_ok(self, report: Dict[str, Any]) -> None:
        """只渲染摘要 + Top-N：不把完整组合结果搬进 UI。"""
        report = report or {}
        agg = report.get("aggregate") or {}
        best = agg.get("best") or {}
        best_kpi = best.get("metrics") or {}
        elapsed = float(report.get("elapsed_ms") or 0.0) / 1000.0
        self.summary_lbl.setText(
            f"完成 {report.get('run_count', 0)}/{report.get('combo_count', 0)} 个组合 · "
            f"耗时 {elapsed:.1f}s · 平均夏普 {agg.get('mean_sharpe')} · "
            f"最优夏普 {_num(best_kpi.get('sharpe'))}"
        )
        self.summary_lbl.setStyleSheet(status_qss("success", self._theme, extra="padding:4px 6px;"))

        top = report.get("top") or []
        self.tbl.setRowCount(len(top))
        for i, item in enumerate(top):
            kpi = item.get("kpi") or item.get("metrics") or {}
            params_txt = ", ".join(f"{k}={v}" for k, v in (item.get("params") or {}).items())
            self.tbl.setItem(i, 0, QTableWidgetItem(str(i + 1)))
            self.tbl.setItem(i, 1, QTableWidgetItem(params_txt))
            self.tbl.setItem(i, 2, QTableWidgetItem(_num(kpi.get("sharpe"))))
            self.tbl.setItem(i, 3, QTableWidgetItem(_pct(kpi.get("total_return"))))
            self.tbl.setItem(i, 4, QTableWidgetItem(_pct(kpi.get("max_drawdown"))))
        prepare_table(self.tbl)
        self.progress.setValue(100)
        self._set_status(f"扫描完成：Top-{len(top)} 已显示（完整结果未搬入 UI）", "sub")
        self._reset_buttons()

    def _finish_err(self, msg: str) -> None:
        logger.warning("参数网格扫描失败：%s", msg)
        self.summary_lbl.setText("扫描失败")
        self.summary_lbl.setStyleSheet(status_qss("danger", self._theme, extra="padding:4px 6px;"))
        self._set_status(f"❌ 扫描失败：{msg}（先减少组合数或确认行情源可用后重试）", "danger")
        self.progress.setValue(0)
        self._reset_buttons()

    def _finish_cancelled(self) -> None:
        self.summary_lbl.setText("已取消：不渲染半截结果")
        self.summary_lbl.setStyleSheet(status_qss("warning", self._theme, extra="padding:4px 6px;"))
        self._set_status("已取消（未生成 Top-N）", "warning")
        self.progress.setValue(0)
        self._reset_buttons()

    def _reset_buttons(self) -> None:
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self._worker = None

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


def _num(v: Any) -> str:
    """数值格式化：None → “—”，否则保留两位。"""
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _pct(v: Any) -> str:
    """百分比格式化：None → “—”，否则保留两位百分比。"""
    try:
        return f"{float(v) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "—"


__all__ = [
    "CHECK_LABELS",
    "REGISTRY_KEYS",
    "GRID_PRESETS",
    "registry_key",
    "grid_preset",
    "parse_grid_text",
    "run_status_text",
    "replay_conclusion",
    "RunHistoryDialog",
    "ReplayCheckDialog",
    "GridSweepDialog",
]
