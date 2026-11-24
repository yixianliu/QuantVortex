"""轻量级独立回测页（R10 原型）。

复用现有 Backtester + BacktestPerfChart 架构，提供用户可配置的单策略回测：
    1. 选择合约 + 周期 + 策略类型
    2. 调整策略参数（动态生成参数控件）
    3. 设定起止日期 + 初始资金
    4. 后台运行回测
    5. 展示资金曲线 + 绩效指标 + 成交摘要

数据源：复用 mdm.feed（synthetic/sina/akshare/csv），支持离线回测。
仅依赖 PyQt6 / numpy / pandas，无第三方依赖。

M1-08（2026-10-01）：表单校验加固
    ① 起止日期 QLineEdit → QDateEdit(calendarPopup=True)，杜绝手输 2026-13-99；
    ② 起 < 止 校验 + inline 红色提示（QLabel，不弹 MessageBox）；
    ③ work() 的 bare `except Exception` → `logger.exception` + 分类提示（日期/数据/策略）；
    ④ set_theme 刷新 KPI 时保留原行为。
"""

from __future__ import annotations

import logging
from typing import Dict

from PyQt6.QtCore import QDate
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QVBoxLayout,
    QHBoxLayout,
    QComboBox,
    QPushButton,
    QLabel,
    QTableWidgetItem,
    QGroupBox,
    QFormLayout,
    QLineEdit,
    QDoubleSpinBox,
    QSpinBox,
    QDateEdit,
    QCheckBox,
    QFileDialog,
)

from .pages import BasePage, symbol_code, symbol_label, PERIODS, PERIOD_LABEL
from .widgets import (
    PageHeader,
    StatCard,
    pal,
    prepare_table,
    ToolBar,
    ProvenanceBadge,
)
from .states import DataGrid  # M4-08：统一表格能力（排序 / 右键菜单 / 列显隐 / 空态）
from .design_system import status_qss, status_color
from ..backtest.backtester import Backtester
from ..app.service_locator import request

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 策略注册表（与 backtest_page.py 保持一致）
# ---------------------------------------------------------------------------
STRATEGIES = [
    ("趋势跟踪", "TrendFollowing"),
    ("突破交易", "Breakout"),
    ("网格交易", "Grid"),
    ("马丁策略", "Martingale"),
    ("均值回归", "MeanReversion"),
    ("跨期套利", "CalendarSpread"),
    ("跨品种套利", "CrossInstrumentSpread"),
    ("期现套利", "SpotFuturesBasis"),
]

# 参数控件定义：(key, label, default, spin_type)
# spin_type: "int" | "float" | "date"
PARAM_DEFS: Dict[str, list] = {
    "TrendFollowing": [
        ("fast", "快线周期", 10, "int"),
        ("slow", "慢线周期", 30, "int"),
        ("atr_period", "ATR周期", 14, "int"),
        ("stop_mult", "止损倍数", 2.0, "float"),
        ("lots", "手数", 1, "int"),
    ],
    "Breakout": [
        ("period", "突破周期", 20, "int"),
        ("atr_period", "ATR周期", 14, "int"),
        ("stop_mult", "止损倍数", 2.0, "float"),
        ("lots", "手数", 1, "int"),
    ],
    "Grid": [
        ("grid_step", "网格间距", 20.0, "float"),
        ("grid_count", "网格层数", 10, "int"),
        ("lots_per_grid", "每层手数", 1, "int"),
    ],
    "Martingale": [
        ("base_qty", "基础手数", 1, "int"),
        ("multiplier", "倍投倍数", 2, "int"),
        ("max_layers", "最大层数", 4, "int"),
        ("rsi_period", "RSI周期", 14, "int"),
        ("oversold", "超卖阈值", 30, "int"),
        ("overbought", "超买阈值", 55, "int"),
        ("take_profit", "止盈比例", 0.01, "float"),
        ("stop_loss", "止损比例", 0.02, "float"),
    ],
    "MeanReversion": [
        ("period", "周期", 20, "int"),
        ("num_std", "标准差倍数", 2.0, "float"),
        ("lots", "手数", 1, "int"),
    ],
}


# 默认起止日期：2023-01-01 / 2024-12-31（与旧 QLineEdit 字面量一致）
DEFAULT_START_DATE = QDate(2023, 1, 1)
DEFAULT_END_DATE = QDate(2024, 12, 31)
# QDateEdit 允许的最小/最大年份：1990-01-01 至 2100-12-31（覆盖真实合约历史与展期）
DATE_MIN = QDate(1990, 1, 1)
DATE_MAX = QDate(2100, 12, 31)

#: 真实主力换月开关的提示文案（第 8 期：默认关，开启时必须说明代价与失败方式）
DOM_ROLL_TIP = (
    "开启后按真实主力合约链换月并计入换月成本；需联网取合约链、耗时较长。"
    "关闭（默认）时沿用自然月近似。若合约链缺失将显式报错，不会静默退回近似。"
    "仅日线周期可用。"
)


def _default_dom_roll(config) -> bool:
    """读取配置中的 ``backtest.enable_dominant_roll``（默认 False）。

    兼容两种入参：ConfigManager（点分路径 get）与 Config dataclass；
    任何异常都回落 False，保证“默认关”这一硬约束不被打破。
    """
    try:
        if config is not None and hasattr(config, "get"):
            return bool(config.get("backtest.enable_dominant_roll", False))
        if config is not None and hasattr(config, "backtest"):
            return bool(getattr(config.backtest, "enable_dominant_roll", False))
    except Exception:  # noqa: BLE001
        return False
    return False


class SimpleBacktestPage(BasePage):
    """轻量级独立回测页（R10 原型）。"""

    def __init__(self, mdm, store=None, config=None, session=None):
        """初始化相关对象。

        参数:
            mdm
            store
            config
            session"""
        super().__init__(mdm, store, config, session)
        self.PAGE_KEY = "simple_backtest"
        self._running = False
        self._last_result = None
        self._param_widgets: dict = {}
        self._build()

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    def _build(self) -> None:
        """构建相关对象。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)
        root.addWidget(PageHeader("独立回测", "选择合约 · 配置策略 · 运行回测 · 查看绩效"))

        # ---- 控制区 ----
        ctl = QHBoxLayout()
        ctl.addWidget(QLabel("合约:"))
        self.sym_cb = QComboBox()
        self.sym_cb.setMinimumWidth(140)
        for r in self.mdm.universe:
            self.sym_cb.addItem(symbol_label(r), symbol_code(r))
        ctl.addWidget(self.sym_cb)

        ctl.addWidget(QLabel("周期:"))
        self.per_cb = QComboBox()
        for p in PERIODS:
            self.per_cb.addItem(PERIOD_LABEL[p], p)
        ctl.addWidget(self.per_cb)

        ctl.addWidget(QLabel("策略:"))
        self.strat_cb = QComboBox()
        for name, cls_name in STRATEGIES:
            self.strat_cb.addItem(name, cls_name)
        self.strat_cb.currentIndexChanged.connect(self._on_strat_change)
        ctl.addWidget(self.strat_cb)

        # 阶段 3：数据来源常驻水印（合成/陈旧行情不能当真实结论）
        self.prov_badge = ProvenanceBadge(theme=self._theme)
        ctl.addWidget(self.prov_badge)

        ctl.addStretch(1)
        root.addWidget(ToolBar(ctl))

        # ---- 参数区 ----
        self.param_group = QGroupBox("策略参数")
        self.param_form = QFormLayout(self.param_group)
        self.param_form.setSpacing(6)
        root.addWidget(self.param_group)

        # ---- 日期 + 资金区（M1-08：QLineEdit → QDateEdit）----
        date_row = QHBoxLayout()
        date_row.addWidget(QLabel("起始日期:"))
        self.start_edit = QDateEdit()
        self.start_edit.setCalendarPopup(True)
        self.start_edit.setMinimumDate(DATE_MIN)
        self.start_edit.setMaximumDate(DATE_MAX)
        self.start_edit.setDate(DEFAULT_START_DATE)
        self.start_edit.setDisplayFormat("yyyy-MM-dd")
        date_row.addWidget(self.start_edit)
        date_row.addWidget(QLabel("结束日期:"))
        self.end_edit = QDateEdit()
        self.end_edit.setCalendarPopup(True)
        self.end_edit.setMinimumDate(DATE_MIN)
        self.end_edit.setMaximumDate(DATE_MAX)
        self.end_edit.setDate(DEFAULT_END_DATE)
        self.end_edit.setDisplayFormat("yyyy-MM-dd")
        date_row.addWidget(self.end_edit)
        date_row.addWidget(QLabel("初始资金:"))
        self.capital_spin = QDoubleSpinBox()
        self.capital_spin.setRange(10000, 10000000)
        self.capital_spin.setValue(1000000)
        self.capital_spin.setSuffix(" 元")
        date_row.addWidget(self.capital_spin)
        date_row.addStretch(1)
        root.addLayout(date_row)

        # M1-08: inline 校验提示（默认隐藏，仅在起>止时显示红色）
        self._validation_hint = QLabel("")
        self._validation_hint.setStyleSheet(
            status_qss("danger", self._theme, extra="padding:2px 4px;")
        )
        self._validation_hint.hide()
        root.addWidget(self._validation_hint)

        # 监听日期变化以更新校验状态
        self.start_edit.dateChanged.connect(self._on_date_change)
        self.end_edit.dateChanged.connect(self._on_date_change)

        # ---- 运行按钮 ----
        run_row = QHBoxLayout()
        self.run_btn = QPushButton("🚀 开始回测")
        self.run_btn.setObjectName("primary")
        self.run_btn.setMinimumHeight(36)
        self.run_btn.clicked.connect(self._run_backtest)
        run_row.addWidget(self.run_btn)
        # 阶段 3 第二批：运行中可取消（协作式中断，内核既有 should_abort 检查点）
        self.cancel_btn = QPushButton("⏹ 取消")
        self.cancel_btn.setObjectName("secondary")
        self.cancel_btn.setMinimumHeight(36)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setToolTip("取消当前回测：在下一个 K 线检查点停止，不生成结果")
        self.cancel_btn.clicked.connect(self._cancel_backtest)
        run_row.addWidget(self.cancel_btn)
        # 第 8 期：真实主力换月开关（接配置 backtest.enable_dominant_roll，默认关）
        self.dom_roll_chk = QCheckBox("真实主力换月")
        self.dom_roll_chk.setToolTip(DOM_ROLL_TIP)
        self.dom_roll_chk.setChecked(_default_dom_roll(self.config))
        self.dom_roll_chk.toggled.connect(self._on_dom_roll_toggled)
        self.per_cb.currentIndexChanged.connect(self._sync_dom_roll_state)
        self._sync_dom_roll_state()
        run_row.addWidget(self.dom_roll_chk)
        # 第 8 期：开关旁常驻代价说明（不能只靠 tooltip，用户不该点开才知道代价）
        self.dom_roll_cost_lbl = QLabel(
            "代价：需联网取合约链 · 耗时显著增加 · 链不完整直接报错（不回退近似）"
        )
        self.dom_roll_cost_lbl.setStyleSheet(status_qss("sub", self._theme, size="font_caption"))
        run_row.addWidget(self.dom_roll_cost_lbl)
        run_row.addStretch(1)
        root.addLayout(run_row)

        # ---- 结果操作区（第 8 期：导出结果 + 一键去预测）----
        # 说明：导出依赖第 3 期已落地的 futures_quant/backtest/export.export_result，
        # UI 只调用现有 API，不自造内核接口。
        res_row = QHBoxLayout()
        self.export_btn = QPushButton("📤 导出结果")
        self.export_btn.setObjectName("secondary")
        self.export_btn.setEnabled(False)
        self.export_btn.setToolTip(
            "导出 CSV/JSON：指标、资金曲线、成交明细、参数快照与数据指纹（需先跑一次回测）"
        )
        self.export_btn.clicked.connect(self._export_result)
        res_row.addWidget(self.export_btn)
        # 第 8 期：把第 3 期已落地的「复跑校验 / 运行历史 / 参数网格」接进 UI
        self.replay_btn = QPushButton("🔁 复跑校验")
        self.replay_btn.setObjectName("secondary")
        self.replay_btn.setToolTip(
            "对本次（或历史）运行按 run_id 复跑并逐项比对 7 项指纹；"
            "参数口径已变更的老记录只作审计，不显示为通过"
        )
        self.replay_btn.clicked.connect(self._open_replay)
        res_row.addWidget(self.replay_btn)
        self.history_btn = QPushButton("📚 运行历史")
        self.history_btn.setObjectName("secondary")
        self.history_btn.setToolTip(
            "查看 backtest_runs 新表的运行记录（只读），可导出所选记录或对其复跑校验"
        )
        self.history_btn.clicked.connect(self._open_history)
        res_row.addWidget(self.history_btn)
        self.grid_btn = QPushButton("🧪 参数网格")
        self.grid_btn.setObjectName("secondary")
        self.grid_btn.setToolTip(
            "按 expand_grid 展开参数组合并后台批量回测：有进度、可取消，"
            "界面只显示摘要与 Top-N（仅支持已注册的单腿策略）"
        )
        self.grid_btn.clicked.connect(self._open_grid_sweep)
        res_row.addWidget(self.grid_btn)
        self.goto_predict_btn = QPushButton("🔮 用该品种去预测")
        self.goto_predict_btn.setObjectName("secondary")
        self.goto_predict_btn.setEnabled(False)
        self.goto_predict_btn.setToolTip(
            "把当前合约/周期带到预测页并自动开始预测（省去切页后再选品种的两步）"
        )
        self.goto_predict_btn.clicked.connect(self._goto_predict)
        res_row.addWidget(self.goto_predict_btn)
        res_row.addStretch(1)
        root.addLayout(res_row)

        # ---- 绩效区 ----
        self.kpi_row = QHBoxLayout()
        self.kpis: dict[str, StatCard] = {}
        # 第 8 期：6 → 10 个 KPI，补足“能不能交易”的判断依据（不删原有指标）
        for label in (
            "总收益",
            "年化收益",
            "最大回撤",
            "夏普比率",
            "胜率",
            "盈亏比",
            "交易笔数",
            "95%VaR",
            "最大连亏",
            "多/空开仓",
        ):
            chip = StatCard(label, "--", theme=self._theme)
            self.kpis[label] = chip
            self.kpi_row.addWidget(chip, 1)
        root.addLayout(self.kpi_row)

        # ---- 图表区 ----
        from .perf_chart import BacktestPerfChart

        self.chart = BacktestPerfChart()
        self.chart.set_title("资金曲线与最大回撤")
        root.addWidget(self.chart, 2)

        # ---- 成交摘要表 ----
        self.trade_tbl = DataGrid(0, 4)
        self.trade_tbl.setHorizontalHeaderLabels(["日期", "方向", "手数", "盈亏(元)"])
        self.trade_tbl.horizontalHeader().setStretchLastSection(True)
        root.addWidget(self.trade_tbl, 1)

        self._on_strat_change(0)
        # 初始校验（构造完成后再跑一次，确保 UI 一致）
        self._on_date_change(DEFAULT_START_DATE)

    # ------------------------------------------------------------------
    # M1-08 表单校验
    # ------------------------------------------------------------------
    def _on_date_change(self, _d: QDate) -> None:
        """日期控件任一变化时刷新校验提示与运行按钮状态。"""
        err = self._validate_dates()
        if err:
            self._validation_hint.setText(f"⚠️ {err}")
            self._validation_hint.show()
            self._validation_hint.setStyleSheet(
                status_qss("danger", self._theme, extra="padding:2px 4px;")
            )
        else:
            self._validation_hint.hide()
        self._update_run_button()

    def _validate_dates(self) -> str:
        """返回错误描述；空字符串表示通过。"""
        start = self.start_edit.date()
        end = self.end_edit.date()
        if not start.isValid() or not end.isValid():
            return "起始或结束日期无效"
        if start == end:
            return "起始日期与结束日期不能相同"
        if start > end:
            return (
                f"起始日期 {start.toString('yyyy-MM-dd')} 必须早于结束日期 "
                f"{end.toString('yyyy-MM-dd')}"
            )
        return ""

    def _update_run_button(self) -> None:
        """根据当前状态启用/禁用运行按钮（校验失败禁用）。"""
        if self._running:
            self.run_btn.setEnabled(False)
            self.run_btn.setText("回测中…")
            return
        self.run_btn.setEnabled(not bool(self._validate_dates()))
        self.run_btn.setText("🚀 开始回测")
        if hasattr(self, "cancel_btn"):
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("⏹ 取消")

    def _cancel_backtest(self) -> None:
        """取消当前回测（协作式中断）。

        痛点：原页面只有进度、没有取消入口，长回测只能干等。
        走 Worker 的 requestInterruption + 内核既有 should_abort 检查点，
        不修改回测算法；已在检查点之外的代码段无法立刻停止，但不会再出结果。
        """
        w = getattr(self, "_bt_worker", None)
        if not self._running or w is None:
            return
        w.requestInterruption()
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setText("取消中…")
        self._toast("已请求取消：回测将在下一个 K 线检查点停止", level="warn")

    # ------------------------------------------------------------------
    # 策略切换
    # ------------------------------------------------------------------
    def _on_strat_change(self, idx: int) -> None:
        """根据选中的策略动态生成参数控件。"""
        cls_name = self.strat_cb.currentData()
        # 清空旧控件
        for i in reversed(range(self.param_form.count())):
            w = self.param_form.itemAt(i).widget()
            if w is not None:
                w.deleteLater()
        self._param_widgets.clear()

        defs = PARAM_DEFS.get(cls_name, [])
        pal()
        for key, label, default, spin_type in defs:
            if spin_type == "int":
                spin = QSpinBox()
                spin.setRange(1, 1000)
                spin.setValue(int(default))
            elif spin_type == "float":
                spin = QDoubleSpinBox()
                spin.setDecimals(2)
                spin.setRange(0.01, 100.0)
                spin.setValue(float(default))
            else:
                spin = QLineEdit(str(default))
            self._param_widgets[key] = spin
            self.param_form.addRow(f"{label} ({key}):", spin)

    def _collect_params(self) -> dict:
        """收集当前参数值。"""
        params = {}
        for key, widget in self._param_widgets.items():
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                params[key] = widget.value()
            else:
                try:
                    params[key] = float(widget.text())
                except ValueError:
                    params[key] = widget.text()
        return params

    def _dates_str(self) -> tuple[str, str]:
        """返回 (start, end) 的 `YYYY-MM-DD` 字符串（QDateEdit → str）。"""
        return (
            self.start_edit.date().toString("yyyy-MM-dd"),
            self.end_edit.date().toString("yyyy-MM-dd"),
        )

    # ------------------------------------------------------------------
    # 回测执行
    # ------------------------------------------------------------------
    def _run_backtest(self) -> None:
        """运行回测 - 使用BacktestService。M1-08：入口加日期校验 + 分类错误提示。"""
        if self._running:
            return
        # M1-08：日期校验前置
        val_err = self._validate_dates()
        if val_err:
            self._validation_hint.setText(f"⚠️ {val_err}")
            self._validation_hint.show()
            self._validation_hint.setStyleSheet(
                status_qss("danger", self._theme, extra="padding:2px 4px;")
            )
            return

        sym = self.sym_cb.currentData()
        per = self.per_cb.currentData()
        strat_cls_name = self.strat_cb.currentData()
        start, end = self._dates_str()
        self.capital_spin.value()
        # 第 8 期：真实主力换月仅支持日线；不满足时给出可行动提示而不是静默忽略
        use_dom_roll = bool(self.dom_roll_chk.isChecked())
        if use_dom_roll and per != "D":
            self._toast(
                "真实主力换月仅支持日线周期：请先把周期切到「日线」，或关闭该开关", level="warning"
            )
            return

        if not sym:
            self._toast("请选择合约")
            return

        self._running = True
        self.run_btn.setEnabled(False)
        self.run_btn.setText("回测中…")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("⏹ 取消")

        def work(worker):
            """处理work - 使用BacktestService。

            M1-08: 去掉裸 `except Exception: pass`；分类捕获（日期/数据/策略）并
            `logger.exception` 记录；向上抛出由 err() 走分类提示。
            阶段 3 第二批：透传 should_abort，让「取消」按钮在回测循环的既有
            检查点生效（不修改回测内核算法）。
            """
            from ..strategy.trend_following import TrendFollowing
            from ..strategy.breakout import Breakout
            from ..strategy.grid import Grid
            from ..strategy.martingale import Martingale
            from ..strategy.mean_reversion import MeanReversion
            from ..strategy.arbitrage import (
                CalendarSpread,
                CrossInstrumentSpread,
                SpotFuturesBasis,
            )
            from ..config.settings import Config
            from ..data.base import Contract

            # 策略映射：常规策略签名 strat_cls(symbol, params={})，套利策略签名 strat_cls(symbol, params_dict)
            strat_map = {
                "TrendFollowing": TrendFollowing,
                "Breakout": Breakout,
                "Grid": Grid,
                "Martingale": Martingale,
                "MeanReversion": MeanReversion,
                "CalendarSpread": CalendarSpread,
                "CrossInstrumentSpread": CrossInstrumentSpread,
                "SpotFuturesBasis": SpotFuturesBasis,
            }
            strat_cls = strat_map.get(strat_cls_name)
            if strat_cls is None:
                raise ValueError(f"未知策略: {strat_cls_name}")

            params = self._collect_params()

            # 尝试使用BacktestService
            try:
                backtest_service = request("backtest_service")
                # 套利策略构造签名为 (symbol, params_dict)，常规策略为 (symbol, params={})
                if strat_cls_name in (
                    "CalendarSpread",
                    "CrossInstrumentSpread",
                    "SpotFuturesBasis",
                ):
                    strategy = strat_cls(symbol=sym, params=params)
                else:
                    strategy = strat_cls(symbol=sym, params={})
                result = backtest_service.run_backtest(
                    sym,
                    start,
                    end,
                    per,
                    warmup=60,
                    strategy=strategy,
                    use_dominant_roll=use_dom_roll,
                    should_abort=worker.isInterruptionRequested,
                )
                return result
            except KeyError as e:
                # 服务未注册：回退到原始实现（这是预期的降级路径，仅 warning）
                logger.warning("backtest_service 未注册（%s），回退到 Backtester 直连", e)
                cfg = Config()
                # 第 8 期：回退路径同样支持真实主力换月；合约链取不到时抛错（不静默降级）
                roll_schedule = None
                if use_dom_roll:
                    from ..data.dominant_chain import build_roll_schedule

                    roll_schedule, _roll_stats = build_roll_schedule(
                        self.mdm.feed, sym.split(".")[0], start, end
                    )
                bt = Backtester(cfg, self.mdm.feed)
                bt.add_contract(Contract(symbol=sym, exchange="TEST"))
                bt.add_strategy(strat_cls(sym, params))
                res = bt.run(
                    sym,
                    start,
                    end,
                    per,
                    warmup=60,
                    roll_schedule=roll_schedule,
                    should_abort=worker.isInterruptionRequested,
                )
                # 兼容原有返回格式
                return {
                    "metrics": res["metrics"],
                    "equity_curve": res["equity_curve"],
                    "trades": res["trades"],
                    # 阶段 3：回退路径同样透传来源元数据（Backtester.run 顶层字段）
                    "data_source": res.get("data_source", "unknown"),
                    "is_synthetic": res.get("is_synthetic", False),
                    "is_stale": res.get("is_stale", False),
                    "as_of": res.get("as_of"),
                    "data_note": res.get("data_note", ""),
                }
            except (ValueError, TypeError) as e:
                # 参数/日期错误：直接上抛给 err() 走分类提示
                logger.exception(
                    "参数或日期错误：sym=%s start=%s end=%s period=%s", sym, start, end, per
                )
                raise ValueError(f"参数错误：{e}") from e
            except Exception as e:
                # 数据源/未预期异常：logger.exception 记录后重抛 RuntimeError
                logger.exception("回测失败：sym=%s start=%s end=%s period=%s", sym, start, end, per)
                raise RuntimeError(f"回测执行失败：{e}") from e

        def done(res: dict) -> None:
            """处理done。

            参数:
                res: dict"""
            self._running = False
            self.run_btn.setEnabled(True)
            self.run_btn.setText("🚀 开始回测")
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("⏹ 取消")
            self._last_result = res
            self._render_result(res)

        def err(e: str) -> None:
            """处理err（M1-08：分类提示）。"""
            self._running = False
            self.run_btn.setEnabled(True)
            self.run_btn.setText("🚀 开始回测")
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("⏹ 取消")
            # 分类：数据源 / 参数 / 其他
            msg_lower = str(e).lower()
            if "数据" in e or "data" in msg_lower or "feed" in msg_lower:
                level = "warning"
                prefix = "⚠️ 数据"
            elif "参数" in e or "日期" in e or "value" in msg_lower or "unknown" in msg_lower:
                level = "error"
                prefix = "❌ 参数"
            else:
                level = "error"
                prefix = "❌ 回测"
            self._toast(f"{prefix}失败: {e}", level=level)

        def cancelled() -> None:
            """协作式中断回调：恢复界面，不渲染半截结果。"""
            self._running = False
            self.run_btn.setEnabled(True)
            self.run_btn.setText("🚀 开始回测")
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.setText("⏹ 取消")
            self._toast("回测已取消（未生成结果）", level="warn")

        self._bt_worker = self._run_worker(work, done, on_err=err, on_interrupted=cancelled)

    def _render_result(self, res: dict) -> None:
        """渲染回测结果到图表 + KPI + 成交表。"""
        metrics = res.get("metrics", {})
        equity = res.get("equity_curve", [])
        trades = res.get("trades", [])

        # 数据来源水印（BacktestService 透传；直连回退路径由 last_provenance 补齐）
        self.prov_badge.set_provenance(
            data_source=res.get("data_source", "unknown"),
            is_synthetic=res.get("is_synthetic", False),
            is_stale=res.get("is_stale", False),
            as_of=res.get("as_of"),
            note=res.get("data_note", res.get("note", "")),
        )

        # 资金曲线
        if equity:
            eq_vals = [float(e[1]) for e in equity]
            dates = [str(e[0])[:10] for e in equity]
            self.chart.set_data(eq_vals, dates=dates, has_trades=bool(trades))
            self.chart.set_metrics(metrics)
        else:
            self.chart.clear()

        # KPI 卡
        p = pal()
        total_ret = metrics.get("total_return", 0.0)
        ann_ret = metrics.get("annual_return", 0.0)
        max_dd = metrics.get("max_drawdown", 0.0)
        sharpe = metrics.get("sharpe", None)
        win_rate = metrics.get("win_rate", 0.0)
        profit_factor = metrics.get("profit_factor", 0.0)

        self.kpis["总收益"].set_value(
            f"{total_ret*100:+.2f}%", p["up"] if total_ret >= 0 else p["down"]
        )
        self.kpis["年化收益"].set_value(f"{ann_ret*100:+.2f}%" if ann_ret is not None else "--")
        self.kpis["最大回撤"].set_value(f"{max_dd*100:.2f}%", p["down"])
        self.kpis["夏普比率"].set_value(f"{sharpe:.2f}" if sharpe is not None else "--")
        self.kpis["胜率"].set_value(f"{win_rate*100:.1f}%", p["text"])
        self.kpis["盈亏比"].set_value(f"{profit_factor:.2f}" if profit_factor is not None else "--")

        # 第 8 期新增 KPI（与原有 6 项并列展示，不替换任何旧指标）
        n_trades = metrics.get("num_closing_trades", metrics.get("num_fills"))
        var95 = metrics.get("var_95")
        max_cl = metrics.get("max_consecutive_loss")
        long_o = metrics.get("long_opens")
        short_o = metrics.get("short_opens")
        self.kpis["交易笔数"].set_value(f"{int(n_trades)}" if n_trades is not None else "--")
        self.kpis["95%VaR"].set_value(
            f"{float(var95)*100:.2f}%" if var95 is not None else "--",
            status_color("danger", self._theme) if var95 is not None else "",
        )
        self.kpis["最大连亏"].set_value(
            f"{int(max_cl)} 笔" if max_cl is not None else "--",
            status_color("danger", self._theme) if max_cl else "",
        )
        if long_o is not None or short_o is not None:
            self.kpis["多/空开仓"].set_value(f"{int(long_o or 0)} / {int(short_o or 0)}")

        # 有结果后开放“导出/去预测”
        self.export_btn.setEnabled(True)
        self.goto_predict_btn.setEnabled(True)

        # 成交摘要（取最近 50 笔）：trade 条目可能为 dict（Mock/service 返回）
        # 也可能为对象（Backtester 直连），两种格式均需安全读取。
        def _tget(t, key, default=None):
            if isinstance(t, dict):
                return t.get(key, default)
            return getattr(t, key, default)

        def _tdirection(t) -> str:
            v = _tget(t, "direction", None)
            if v is None:
                return "--"
            return getattr(v, "value", str(v))

        self.trade_tbl.setRowCount(min(len(trades), 50))
        for i, t in enumerate(trades[-50:]):
            dt = _tget(t, "datetime", "")
            self.trade_tbl.setItem(i, 0, QTableWidgetItem(str(dt)[:19]))
            self.trade_tbl.setItem(i, 1, QTableWidgetItem(_tdirection(t)))
            qty = _tget(t, "quantity", 0)
            self.trade_tbl.setItem(i, 2, QTableWidgetItem(str(qty)))
            pnl = _tget(t, "pnl", 0.0)
            try:
                pnl = float(pnl)
            except (TypeError, ValueError):
                pnl = 0.0
            pnl_item = QTableWidgetItem(f"{pnl:.2f}")
            pnl_color = p["up"] if pnl >= 0 else p["down"]
            pnl_item.setForeground(QColor(pnl_color))
            self.trade_tbl.setItem(i, 3, pnl_item)
        prepare_table(self.trade_tbl)

        # Toast 提示
        if total_ret > 0:
            self._toast(f"✅ 回测完成：总收益 {total_ret*100:+.2f}%，夏普 {sharpe or 0:.2f}")
        elif total_ret < 0:
            self._toast(f"⚠️ 回测完成：总收益 {total_ret*100:+.2f}%（亏损）")
        else:
            self._toast("⚠️ 回测完成：无成交记录")

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _sync_dom_roll_state(self) -> None:
        """周期不是日线时禁用换月开关（并说明原因），避免用户勾了却跑不起来。"""
        if not hasattr(self, "dom_roll_chk"):
            return
        is_daily = self.per_cb.currentData() == "D"
        if not is_daily and self.dom_roll_chk.isChecked():
            self.dom_roll_chk.setChecked(False)
        self.dom_roll_chk.setEnabled(is_daily)
        self.dom_roll_chk.setToolTip(
            DOM_ROLL_TIP if is_daily else "真实主力换月仅支持日线：请先把周期切到「日线」再开启"
        )
        if hasattr(self, "dom_roll_cost_lbl"):
            if is_daily:
                self.dom_roll_cost_lbl.setText(
                    "代价：需联网取合约链 · 耗时显著增加 · 链不完整直接报错（不回退近似）"
                )
                self.dom_roll_cost_lbl.setStyleSheet(
                    status_qss("sub", self._theme, size="font_caption")
                )
            else:
                self.dom_roll_cost_lbl.setText("仅日线周期可用：切到「日线」后可开启真实主力换月")
                self.dom_roll_cost_lbl.setStyleSheet(
                    status_qss("warning", self._theme, size="font_caption")
                )

    def _on_dom_roll_toggled(self, checked: bool) -> None:
        """真实主力换月开关：开启时用警告色并显式提示代价（不静默生效）。"""
        color = status_color("warning" if checked else "sub", self._theme)
        self.dom_roll_chk.setStyleSheet(f"color:{color};")
        if checked:
            self._toast("已开启真实主力换月：需联网取合约链、耗时较长；仅日线可用", level="warning")

    def _export_result(self) -> None:
        """导出最近一次回测结果（CSV/JSON），依赖第 3 期 export_result。"""
        if not self._last_result:
            self._toast("请先运行一次回测，再导出结果", level="warning")
            return
        outdir = QFileDialog.getExistingDirectory(self, "选择导出目录", "")
        if not outdir:
            return
        try:
            from ..backtest.export import export_result

            paths = export_result(
                self._last_result,
                outdir,
                prefix=f"bt_{symbol_code(self.sym_cb.currentData())}_{self.per_cb.currentData()}",
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("导出回测结果失败")
            self._toast(f"❌ 导出失败：{e}（请检查目录写权限后重试）", level="error")
            return
        self._toast(f"✅ 已导出 {len(paths)} 个文件到 {outdir}")

    def _goto_predict(self) -> None:
        """一键把当前合约/周期带到预测页并自动预测（主线压缩）。"""
        sym = self.sym_cb.currentData()
        if not sym:
            self._toast("请先选择合约，再去预测", level="warning")
            return
        self.navigate_requested.emit(
            "predict_ops",
            {
                "symbol": sym,
                "period": self.per_cb.currentData(),
                "auto_run": True,
            },
        )

    # ------------------------------------------------------------------
    # 第 8 期：运行历史 / 复跑校验 / 参数网格（调用第 3 期已落地 API）
    # ------------------------------------------------------------------
    def _open_history(self) -> None:
        """打开运行历史（只读）：导出所选 / 复跑校验所选。"""
        from .backtest_runs_dialog import RunHistoryDialog

        RunHistoryDialog(parent=self, theme=self._theme).exec()

    def _open_replay(self) -> None:
        """复跑校验最近一次结果；无 run_id 时引导到运行历史，不静默。"""
        from .backtest_runs_dialog import ReplayCheckDialog

        run_id = str((self._last_result or {}).get("run_id") or "")
        if not run_id:
            self._toast(
                "本次结果没有 run_id（未写入 backtest_runs 新表）：已打开「运行历史」，"
                "请选中一条记录后点「复跑校验所选」",
                level="warning",
            )
            self._open_history()
            return
        try:
            from ..storage.backtest_store import get_backtest_store

            store = get_backtest_store()
            rec = store.get_run(run_id) or {"run_id": run_id}
        except Exception as e:  # noqa: BLE001
            logger.exception("读取运行记录失败：run_id=%s", run_id)
            self._toast(
                f"❌ 读取运行记录失败：{e}（可改用「运行历史」查看只读列表后重试）", level="error"
            )
            return
        ReplayCheckDialog(
            page=self, run_id=run_id, rec=rec, store=store, theme=self._theme, parent=self
        ).exec()

    def _open_grid_sweep(self) -> None:
        """参数网格扫描（后台线程 + 进度 + 取消；仅支持已注册单腿策略）。"""
        from .backtest_runs_dialog import GridSweepDialog, registry_key

        cls_name = self.strat_cb.currentData()
        if registry_key(cls_name) is None:
            self._toast(
                f"「{self.strat_cb.currentText()}」是套利策略，参数网格仅支持已注册的单腿策略："
                "趋势跟踪 / 突破 / 网格 / 马丁 / 均值回归",
                level="warning",
            )
            return
        GridSweepDialog(page=self, theme=self._theme, parent=self).exec()

    def set_theme(self, t: str) -> None:
        """设置主题。

        参数:
            t: str"""
        super().set_theme(t)
        # 第 8 期：主题切换后同步重算内联状态色（校验提示/换月开关）
        self._validation_hint.setStyleSheet(
            status_qss("danger", self._theme, extra="padding:2px 4px;")
        )
        self._on_dom_roll_toggled(self.dom_roll_chk.isChecked())
        self._sync_dom_roll_state()
        # 刷新 KPI 颜色
        pal()
        if self._last_result:
            self._render_result(self._last_result)
