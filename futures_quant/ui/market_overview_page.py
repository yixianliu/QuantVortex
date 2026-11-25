"""行情全景 · 统一市场监控总览页。

将原「行情全景（实时行情）」与「市场全景（强弱/量能/资金流）」合并为
一站式的期货市场全景视图，并新增「财经资讯 + 资讯智能解读」板块：

  - 实时行情：K 线图 + 盘口快照（最新价/涨跌/幅度/成交量/持仓量/资金流）+ 全市场速览表；
  - 市场全局：涨跌家数 / 市场广度 / 资金净流入 / 平均涨跌 / 领涨领跌板块 / 温度计 KPI，
             板块强度榜、涨跌分布与温度计；
  - 基本面关键指标：持仓异动（全市场持仓量变化）、供需 / 库存信号（由财经资讯 云端研判得出）；
  - 榜单：领涨榜 / 领跌榜 / 资金流向榜 / 板块明细；
  - 财经资讯 + 资讯解读：并发爬取 11 个财经资讯源（财联社 / 东方财富 / 和讯 / 同花顺 /
             华尔街见闻 / 金十 / 新浪财经 / 期货日报 / 中证网 / 证券时报 / 凤凰财经），
             经 KP模型与规则引擎做情绪 / 供需 / 趋势研判，并基于【可信度加权偏置 +
             跨源一致性 + 信源覆盖度】输出综合置信度、趋势、风险、关注建议、
             关键事件、活跃品种与可操作洞察。

数据依赖：MarketDataManager（行情中枢）与 AnalysisStore（存储）；新闻来自 news_feed。
"""

from __future__ import annotations

import csv
import datetime as dt
import time
import os
import shutil
import tempfile
import zipfile

import pandas as pd
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QComboBox,
    QPushButton,
    QLabel,
    QTextEdit,
    QTableWidgetItem,
    QHeaderView,
    QFrame,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QFileDialog,
    QProgressBar,
)

from .widgets import (
    PageHeader,
    StatCard,
    ConfidenceBar,
    color_pnl,
    pal,
    PALETTE,
    ToolBar,
    SectionHeader,
    StatusTile,
    ResponsiveRow,
    FlowLayout,
    RankTable,
    _fmt_hands,
    _fmt_yi,
)
from .states import DataGrid  # M4-08：统一表格能力（排序 / 右键菜单 / 列显隐 / 空态）
from .pages import BasePage, symbol_code, symbol_label, PERIODS, PERIOD_LABEL
from ..indicators.tech import add_indicators
from ..data.base import provenance_text

# news_feed 延迟导入：仅在用户点击「KP资讯解读」时才加载，避免启动时触发爬虫模块


def _level_weight(level) -> float:
    """新闻重要度权重（与 news_feed 保持一致）。"""
    try:
        lv = str(level or "").upper()
    except Exception:
        lv = ""
    if lv in ("A", "3"):
        return 1.5
    if lv in ("B", "2"):
        return 1.0
    if lv in ("C", "1"):
        return 0.6
    return 0.8


def _fmt_lots(v) -> str:
    """手数格式化（万/亿），用于主力合约卡片的成交量与持仓量。"""
    try:
        x = float(v or 0.0)
    except (TypeError, ValueError):
        return "--"
    if x >= 1e8:
        return f"{x / 1e8:.2f}亿"
    if x >= 1e4:
        return f"{x / 1e4:.1f}万"
    return f"{x:.0f}"


def _news_overall_bias(news: dict) -> float:
    """全市场资讯整体情绪偏置（时间衰减加权，∈[-1, 1]）。"""
    items = (news or {}).get("items", [])
    if not items:
        return 0.0
    now = time.time()
    half_life = 24 * 3600.0
    wpos = wneg = 0.0
    for it in items:
        s = float(it.get("sentiment", 0))
        w = _level_weight(it.get("level"))
        ctime = it.get("ctime") or 0
        if ctime:
            age = max(0.0, now - float(ctime))
            w *= 0.3 + 0.7 * (0.5 ** (age / half_life))
        if s > 0:
            wpos += w * s
        elif s < 0:
            wneg += -w * s
    return (wpos - wneg) / (wpos + wneg) if (wpos + wneg) else 0.0


class MarketOverviewPage(BasePage):
    """统一的期货市场全景视图。"""

    def __init__(self, mdm, store, config=None, session=None):
        """初始化相关对象。

        参数:
            mdm
            store
            config
            session"""
        super().__init__(mdm, store, config, session)
        self.PAGE_KEY = "market"
        dft = symbol_code(mdm.universe[0])
        if session is not None:
            self.cur_symbol, self.cur_period = session.get_page_selection("market", dft, "D")
        else:
            self.cur_symbol, self.cur_period = dft, "D"
        self.cur_cat = "全部"
        self._live = False
        self._news = None  # 最近一次抓取的全市场资讯
        self._news_autoloaded = False  # 页面首次显示时自动拉取一次
        self._pano_lazy = False  # 首次 showEvent 时延迟加载全景
        self._ai_analysis = None  # 最近一次 AI 综合研判（市场级）
        self._tech = None  # 最近一次技术面研判（当前品种级）
        self._market_ctx = {}  # 市场全局上下文（强弱/涨跌家数/资金/情绪）
        self._news_sent = (0, 0, 0)  # 资讯情绪分布 (bull, bear, neutral)
        self._sd_rows = []  # 最近一次供需信号行（主题切换时重建列表用）
        # M4-10：compute_panorama 结果 5s 缓存，避免重复计算重复行情
        self._pano_cache: dict[str, pd.DataFrame] = {}
        self._pano_cache_ts: dict[str, float] = {}
        self._pano_loading = False  # 阶段 3：全景异步刷新进行中（防重入）
        self._pano_pending = False  # 加载期间用户又切了周期/板块 → 完成后补刷
        # 第 2 期 P0-3：主力合约卡片异步加载状态（seq 用于丢弃过期结果）
        self._dom_loading = False
        self._dom_key = ""
        self._dom_seq = 0
        self.status_tiles = []  # 实时行情四状态灯（强弱/涨跌家数/资金/情绪）
        self.temp_lbl = QLabel("—")  # 市场温度计标签（默认值，防止 set_theme 报错）
        self.temp_bar = ConfidenceBar(0.5)  # 市场温度计条（默认值，防止 refresh_pano 报错）
        self.breadth_ext_lbl = QLabel()  # 涨跌分布扩展统计标签（默认值，防止 refresh_pano 报错）
        self.breadth_ext_lbl.setWordWrap(False)
        # M4-08：全市场速览表改用 DataGrid（排序 / 右键复制·导出 CSV / 列显隐 / 空态 / 主题刷新）
        self.watch = DataGrid(
            0, 6, empty_title="暂无行情数据", empty_subtitle="等待数据源连接"
        )  # 全市场速览表（合约/最新价/涨跌幅/量比/持仓变化%/资金净流入）
        self.watch.setMinimumHeight(240)
        self.watch.setHorizontalHeaderLabels(
            ["合约", "最新价", "涨跌幅%", "量比", "持仓变化%", "资金净流入"]
        )
        self.watch.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.watch.horizontalHeader().setStretchLastSection(True)
        self.watch.horizontalHeader().setMinimumSectionSize(96)
        self.watch.set_row_action(self._on_pick)  # 双击行 → 切换到该合约
        self._build()

    # ==================================================================
    # 构建
    # ==================================================================
    def _build(self):
        """构建相关对象。"""
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)
        root.addWidget(
            PageHeader(
                "行情全景",
                "全市场实时行情 · 板块强弱轮动 · 持仓 / 供需基本面 · 财经资讯 资讯智能解读 —— 一站式期货市场全景",
            )
        )

        # ---- 控制条 ----
        ctl = QHBoxLayout()
        self.sym_cb = QComboBox()
        self.sym_cb.setMinimumWidth(170)
        for r in self.mdm.universe:
            self.sym_cb.addItem(symbol_label(r), symbol_code(r))
        self.sym_cb.setCurrentIndex(max(0, self.sym_cb.findData(self.cur_symbol)))
        self.sym_cb.currentIndexChanged.connect(self._on_symbol)
        self.per_cb = QComboBox()
        for p in PERIODS:
            self.per_cb.addItem(PERIOD_LABEL[p], p)
        self.per_cb.setCurrentIndex(max(0, self.per_cb.findData(self.cur_period)))
        self.per_cb.currentIndexChanged.connect(self._on_period)
        self.cat_cb = QComboBox()
        cats = ["全部"] + sorted({r[2] for r in self.mdm.universe})
        for c in cats:
            self.cat_cb.addItem(c)
        self.cat_cb.setCurrentIndex(max(0, self.cat_cb.findData(self.cur_cat)))
        self.cat_cb.currentIndexChanged.connect(self._on_cat)
        self.live_btn = QPushButton("启动实时")
        self.live_btn.setObjectName("secondary")
        self.live_btn.clicked.connect(self._toggle_live)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setObjectName("secondary")
        self.refresh_btn.clicked.connect(self._refresh_all_async)
        self.news_btn = QPushButton("KP资讯解读")
        self.news_btn.setObjectName("primary")
        self.news_btn.clicked.connect(self._run_news)
        ctl.addWidget(QLabel("合约"))
        ctl.addWidget(self.sym_cb)
        ctl.addWidget(QLabel("周期"))
        ctl.addWidget(self.per_cb)
        ctl.addWidget(QLabel("板块"))
        ctl.addWidget(self.cat_cb)
        ctl.addWidget(self.live_btn)
        ctl.addWidget(self.refresh_btn)
        ctl.addWidget(self.news_btn)
        ctl.addStretch(1)
        # 阶段 0：常驻数据源水印（合成/陈旧数据必须显式可见，避免误当实盘）
        self.prov_badge = QLabel("数据来源：—")
        self.prov_badge.setObjectName("hint")
        self.prov_badge.setStyleSheet("font-size:12px; padding:2px 6px;")
        ctl.addWidget(self.prov_badge)
        root.addWidget(ToolBar(ctl))

        # ---- 双栏仪表盘：左=综合仪表板（顶部KPI+行情速览），右=财经资讯 ----
        # 顶部综合仪表板：实时行情 + 市场全局 + 基本面 + 榜单（独立滚动）
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setHandleWidth(6)

        # 左栏：综合仪表板（所有行情数据）
        left = QScrollArea()
        left.setWidgetResizable(True)
        # 杜绝横向滚动：内容宽度被约束到视口，由内部响应式布局自动重排
        left.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left.setFrameShadow(QFrame.Shadow.Sunken)
        left.setFrameShape(QFrame.Shape.StyledPanel)
        lwid = QWidget()
        lcol = QVBoxLayout(lwid)
        lcol.setContentsMargins(4, 4, 4, 4)
        lcol.setSpacing(6)
        lcol.addWidget(self._build_dashboard())
        lcol.addStretch(1)
        left.setWidget(lwid)
        split.addWidget(left)

        # 右栏：财经资讯 + 资讯智能解读（常驻醒目宽栏）
        right = QScrollArea()
        right.setWidgetResizable(True)
        right.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right.setFrameShadow(QFrame.Shadow.Sunken)
        right.setFrameShape(QFrame.Shape.StyledPanel)
        rwid = QWidget()
        rcol = QVBoxLayout(rwid)
        rcol.setContentsMargins(4, 4, 4, 4)
        rcol.setSpacing(6)
        rcol.addWidget(self._build_news(), 1)
        right.setWidget(rwid)
        split.addWidget(right)

        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        root.addWidget(split, 1)
        # M4-05：构建期主题色 inline 样式集中重绘（保证切主题后被覆盖刷新）
        self._style_static()

    # ------------------------------------------------------------------
    # M4-05：构建期主题色 inline 样式集中管理（消除「inline setStyleSheet 不随
    # 全局 QSS 刷新」缺陷）。本方法在 _build 末尾与 set_theme 中重跑。
    # ------------------------------------------------------------------
    def _style_static(self) -> None:
        """重绘所有构建期主题色 inline 样式。

        这些样式在 _build 时按当时主题设过一次，但 inline setStyleSheet 不会随全局
        QSS 重新应用而刷新；集中到本方法并在 set_theme 中重跑，杜绝切主题后停留在
        旧配色。
        """
        p = pal()
        # 字号基线统一 +1px：修复小字号文字模糊/清晰度不足（浅色主题下 10px 渲染发虚）
        self.quote_time.setStyleSheet(f"font-size:12px;color:{p['sub']};")
        self._oi_hdr.setStyleSheet(f"font-size:12px;font-weight:bold;color:{p['sub']};")
        self._oi_time.setStyleSheet(f"font-size:11px;color:{p['sub']};")
        self._sd_hdr.setStyleSheet(f"font-size:12px;font-weight:bold;color:{p['sub']};")
        self._sd_time.setStyleSheet(f"font-size:11px;color:{p['sub']};")
        self.rank_hint.setStyleSheet(f"font-size:12px;color:{p['sub']};")
        self.rank_count.setStyleSheet(f"font-size:11px;color:{p['sub']};")
        # 主力合约信息块主题色（第 2 期 P0-3）
        self.dom_code.setStyleSheet(f"font-size:21px;font-weight:bold;color:{p['accent2']};")
        self.dom_sub.setStyleSheet(f"font-size:12px;color:{p['sub']};")
        self.dom_state.setStyleSheet(f"font-size:12px;color:{p['sub']};")
        self.dom_roll.setStyleSheet(f"font-size:12px;color:{p['text']};")
        self.dom_prov.setStyleSheet(f"font-size:11px;color:{p['sub']};")
        self.breadth_label.setStyleSheet(f"font-size:12px;color:{p['text']};")
        self.temp_lbl.setStyleSheet(f"color:{p['sub']};")
        self.news_summary.setStyleSheet(
            f"background:{p['card']};border:1px solid {p['border']};"
            f"border-radius:8px;padding:8px 10px;"
        )
        # 涨跌分布三色块：主题色 + 白字（flat 用 bg 反白），与 _refresh_breadth 同色
        self._bg_up.setStyleSheet(
            f"background:{p['up']};color:#fff;font-size:13px;font-weight:bold;border-radius:0;"
        )
        self._bg_flat.setStyleSheet(
            f"background:{p['sub']};color:{p['bg']};font-size:13px;"
            f"font-weight:bold;border-radius:0;"
        )
        self._bg_down.setStyleSheet(
            f"background:{p['down']};color:#fff;font-size:13px;font-weight:bold;border-radius:0;"
        )
        # AI 研判占位（尚未填充）随主题色刷新
        if self._news is None:
            self.ai_view.setHtml(
                f"<div style='font-size:14px;color:{p['sub']};line-height:1.5'>"
                "AI 综合研判将在页面打开后自动生成，请稍候…</div>"
            )
            self.tech_view.setHtml(
                f"<div style='font-size:14px;color:{p['sub']};line-height:1.5'>"
                "选择合约后将自动生成该品种的技术面解读，请稍候…</div>"
            )
        # 卡片标题（板块强度 / 涨跌分布 / 榜单副标题等）主题感知着色，
        # 消除对全局 QSS `QLabel{color}` 的依赖，杜绝深色卡片上黑底黑字
        self._style_card_titles()

    # ------------------------------------------------------------------
    # UX-71: Tab 顺序优化（键盘导航）
    # ------------------------------------------------------------------
    def _setup_tab_order(self) -> None:
        """UX-71: 显式 setTabOrder，保证 Tab 遍历顺序符合视觉阅读顺序。

        顺序：合约选择 → 周期选择 → 板块选择 → 启动实时 → 刷新 → 资讯解读
        """
        from PyQt6.QtWidgets import QApplication

        QApplication.instance().processEvents()  # 确保布局完成

        chain = [
            self.sym_cb,  # 合约
            self.per_cb,  # 周期
            self.cat_cb,  # 板块
            self.live_btn,  # 启动实时
            self.refresh_btn,  # 刷新
            self.news_btn,  # 资讯解读
        ]

        prev = None
        for widget in chain:
            if prev is not None:
                self.setTabOrder(prev, widget)
            prev = widget

    # ------------------------------------------------------------------
    # 综合仪表板：顶部核心指标 + 市场状态 + 板块强度 + 涨跌分布
    # ------------------------------------------------------------------
    def _build_dashboard(self) -> QFrame:
        """构建综合仪表板，整合实时行情、市场全局、基本面、榜单。"""
        box = QFrame()
        box.setObjectName("card")
        bl = QVBoxLayout(box)
        bl.setContentsMargins(8, 6, 8, 6)
        bl.setSpacing(6)

        # 标题栏
        bl.addWidget(self._section_header("📊 综合仪表板", "#3b82f6"))

        # 操作条：一键导出当前全景快照（盘口 + KPI + 六榜单 -> CSV）
        act_bar = QHBoxLayout()
        act_bar.setContentsMargins(0, 0, 0, 0)
        act_bar.addStretch(1)
        self._export_btn = QPushButton("⬇ 导出全部榜单 CSV")
        self._export_btn.setObjectName("export-btn")
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.clicked.connect(self._on_export_all)
        act_bar.addWidget(self._export_btn)
        bl.addLayout(act_bar)

        # 第一部分：当前品种实时行情 + 市场状态总览（响应式两列，窄屏自动堆叠）

        # 左侧：实时行情卡片（StatCard 两层级：主指标一行 + 次指标一行带单位）
        rt_card = QFrame()
        rt_card.setObjectName("card")
        rt_lay = QVBoxLayout(rt_card)
        rt_lay.setContentsMargins(8, 6, 8, 6)
        rt_lay.setSpacing(6)
        rt_lay.addWidget(self._section_header("实时行情", "#3b82f6", badge="当前品种"))
        self.chips = {
            "last": StatCard("最新价", "--", value_size=20, theme=self._theme),
            "chg": StatCard("涨跌", "--", value_size=20, theme=self._theme),
            "pct": StatCard("涨跌幅", "--", value_size=20, theme=self._theme),
            "vol": StatCard("成交量", "--", unit="手", theme=self._theme),
            "oi": StatCard("持仓量", "--", unit="手", theme=self._theme),
            "fund": StatCard("资金流", "--", unit="亿", theme=self._theme),
        }
        # 主指标：最新价 / 涨跌 / 涨跌幅（视觉权重最高）
        rt_primary = QHBoxLayout()
        rt_primary.setSpacing(6)
        for k in ("last", "chg", "pct"):
            rt_primary.addWidget(self.chips[k], 1)
        rt_lay.addLayout(rt_primary)
        # 次指标：成交量 / 持仓量 / 资金流（带显式单位，保证数值精准可读）
        rt_secondary = QHBoxLayout()
        rt_secondary.setSpacing(6)
        for k in ("vol", "oi", "fund"):
            rt_secondary.addWidget(self.chips[k], 1)
        rt_lay.addLayout(rt_secondary)
        self.quote_time = QLabel("行情更新：—")
        self.quote_time.setObjectName("quote-time")
        rt_lay.addWidget(self.quote_time)

        # 右侧：市场状态卡片
        st_card = QFrame()
        st_card.setObjectName("card")
        st_lay = QVBoxLayout(st_card)
        st_lay.setContentsMargins(8, 6, 8, 6)
        st_lay.setSpacing(4)
        st_lay.addWidget(self._section_header("市场状态", "#8b5cf6"))
        self.tile_strength = StatusTile("强弱", self._theme)
        self.tile_adv = StatusTile("涨跌", self._theme)
        self.tile_fund = StatusTile("资金", self._theme)
        self.tile_sent = StatusTile("情绪", self._theme)
        for t in (self.tile_strength, self.tile_adv, self.tile_fund, self.tile_sent):
            self.status_tiles.append(t)
        st_strip = QHBoxLayout()
        st_strip.setSpacing(6)
        for t in (self.tile_strength, self.tile_adv, self.tile_fund, self.tile_sent):
            st_strip.addWidget(t, 1)
        st_lay.addLayout(st_strip)

        bl.addWidget(ResponsiveRow(rt_card, st_card))

        # 第 2 期 P0-3：主力合约信息块
        # 痛点：此前界面只显示「当前品种连续行情」，用户无法知道真实主力是哪个月份合约、
        # 何时换月，回测也一直按自然月近似换月。本卡片把真实主力合约、近/次近月、
        # 最近换月日与数据来源直接摆在首屏，并由后台线程刷新（禁止阻塞 UI）。
        dom_card = QFrame()
        dom_card.setObjectName("card")
        dom_lay = QVBoxLayout(dom_card)
        dom_lay.setContentsMargins(8, 6, 8, 6)
        dom_lay.setSpacing(4)
        dom_lay.addWidget(self._section_header("主力合约", "#16a34a", badge="真实月份合约"))
        dom_head = QHBoxLayout()
        dom_head.setSpacing(8)
        self.dom_code = QLabel("—")
        self.dom_code.setObjectName("dom-code")
        dom_head.addWidget(self.dom_code)
        self.dom_sub = QLabel("正在加载主力合约…")
        self.dom_sub.setObjectName("dom-sub")
        self.dom_sub.setWordWrap(True)
        dom_head.addWidget(self.dom_sub, 1)
        dom_lay.addLayout(dom_head)
        self.dom_state = QLabel("")
        self.dom_state.setObjectName("dom-state")
        self.dom_state.setWordWrap(True)
        dom_lay.addWidget(self.dom_state)
        self.dom_chips = {
            "last": StatCard("最新价", "--", value_size=18, theme=self._theme),
            "chg": StatCard("涨跌", "--", value_size=18, theme=self._theme),
            "vol": StatCard("成交量", "--", unit="手", theme=self._theme),
            "oi": StatCard("持仓量", "--", unit="手", theme=self._theme),
            "settle": StatCard("结算价", "--", theme=self._theme),
        }
        dom_row = QHBoxLayout()
        dom_row.setSpacing(6)
        for k in ("last", "chg", "vol", "oi", "settle"):
            dom_row.addWidget(self.dom_chips[k], 1)
        dom_lay.addLayout(dom_row)
        self.dom_roll = QLabel("换月：—")
        self.dom_roll.setObjectName("dom-roll")
        self.dom_roll.setWordWrap(True)
        dom_lay.addWidget(self.dom_roll)
        self.dom_prov = QLabel("数据来源：—")
        self.dom_prov.setObjectName("dom-prov")
        self.dom_prov.setWordWrap(True)
        dom_lay.addWidget(self.dom_prov)
        bl.addWidget(dom_card)

        # 第二部分：市场全局概览（KPI + 板块强度 + 涨跌分布）
        market_card = QFrame()
        market_card.setObjectName("card")
        mkt_lay = QVBoxLayout(market_card)
        mkt_lay.setContentsMargins(8, 6, 8, 6)
        mkt_lay.setSpacing(6)
        mkt_lay.addWidget(self._section_header("市场全局概览", "#0ea5e9"))

        # KPI 英雄条（统一 StatCard 紧凑模式：标签 + 数值 + 单位，配色随数据）
        self._kpi_cards = {}
        self._kpi = QFrame()
        self._kpi.setObjectName("kpi-panel")
        kpi_wrap = QVBoxLayout(self._kpi)
        kpi_wrap.setContentsMargins(0, 0, 0, 0)
        kpi_wrap.setSpacing(6)
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        kpi_keys = [
            ("up", "上涨"),
            ("down", "下跌"),
            ("flat", "平盘"),
            ("breadth", "广度"),
            ("flow", "资金流"),
            ("avg", "平均"),
            ("lead", "领涨"),
            ("lag", "领跌"),
            ("temp", "温度计"),
        ]
        kpi_subs = {
            "up": "Top 8 上涨合约",
            "down": "Top 8 下跌合约",
            "flat": "持仓 ±0.5% 区间",
            "breadth": "涨跌家数占比",
            "flow": "净资金净流",
            "avg": "涨跌均值",
            "lead": "涨幅前 8 名",
            "lag": "跌幅前 8 名",
            "temp": "市场情绪指数",
        }
        for i, (key, label) in enumerate(kpi_keys):
            # KPI 子标题：根据 key 判断是否为数值类（支持单位显示）
            kpi_sub = kpi_subs.get(key, "")
            # 数值大小： emotion/temp 用 15px，其余用 14px
            vs = 15 if key in ("temp",) else 14
            card = StatCard(
                label,
                "—",
                sub=kpi_sub,
                value_size=vs,
                compact=True,
                theme=self._theme,
            )
            self._kpi_cards[key] = card
            if i < 6:
                row1.addWidget(card, 1)
            else:
                row2.addWidget(card, 1)
        # 家数类指标显式单位，强化数值精度与可读性
        for k in ("up", "down", "flat"):
            if k in self._kpi_cards:
                self._kpi_cards[k].set_unit("家")
        # KPI 卡片悬停统一提示：统一使用 StatCard 自带的悬停效果
        # 且在列表末尾补充「全市场情绪指数」卡片，便于快速概览
        kpi_wrap.addLayout(row1)
        kpi_wrap.addLayout(row2)
        mkt_lay.addWidget(self._kpi)

        # 修复：温度计条与全市场速览表此前仅创建并填充数据，但从未 addWidget
        # 挂载到布局 → 成为 parent=None 孤儿 QWidget，页面析构不覆盖，每个页面实例
        # 泄漏 1 个 DataGrid + 1 个 ConfidenceBar 及子 widget（含 QScrollBar×6、
        # QHeaderView×2 等），跨测试累积触发 qFatal(0xC0000409)。挂载后二者随页面
        # 析构连带删除，同时修复「速览表/温度计条数据已刷新但界面不可见」的功能缺陷。
        mkt_lay.addWidget(self.temp_bar)
        mkt_lay.addWidget(self.watch)

        # 第三部分：板块强度 + 涨跌分布（响应式两列，板块强度条自动换行）
        # 板块强度
        sec_card = QFrame()
        sec_card.setObjectName("card")
        sec_lay = QVBoxLayout(sec_card)
        sec_lay.setContentsMargins(6, 4, 6, 4)
        sec_lay.setSpacing(2)
        self._sec_title = self._card_label("板块强度")
        sec_lay.addWidget(self._sec_title)
        self.sector_strip = QWidget()
        self.sector_strip.setMinimumHeight(32)
        # 改用 FlowLayout：板块标签按宽度自动换行，避免横向溢出
        self.sector_lay = FlowLayout(self.sector_strip)
        self.sector_lay.setSpacing(6)
        sec_lay.addWidget(self.sector_strip)

        # 涨跌分布
        brd_card = QFrame()
        brd_card.setObjectName("card")
        brd_lay = QVBoxLayout(brd_card)
        brd_lay.setContentsMargins(6, 4, 6, 4)
        brd_lay.setSpacing(2)
        self._brd_title = self._card_label("涨跌分布（横向）")
        brd_lay.addWidget(self._brd_title)
        self.breadth_gauge = QWidget()
        self.breadth_gauge.setMinimumHeight(28)
        bg_lay = QHBoxLayout(self.breadth_gauge)
        bg_lay.setContentsMargins(0, 0, 0, 0)
        bg_lay.setSpacing(0)
        self._bg_up = QLabel()
        self._bg_up.setObjectName("bg-up")
        self._bg_flat = QLabel()
        self._bg_flat.setObjectName("bg-flat")
        self._bg_down = QLabel()
        self._bg_down.setObjectName("bg-down")
        for w in (self._bg_up, self._bg_flat, self._bg_down):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bg_lay.addWidget(self._bg_up, 1)
        bg_lay.addWidget(self._bg_flat, 1)
        bg_lay.addWidget(self._bg_down, 1)
        brd_lay.addWidget(self.breadth_gauge)
        self.breadth_label = QLabel()
        self.breadth_label.setWordWrap(True)
        brd_lay.addWidget(self.breadth_label)

        mkt_lay.addWidget(ResponsiveRow(sec_card, brd_card))
        bl.addWidget(market_card)

        # 第四部分：基本面关键指标（核心摘要 + 持仓异动 + 供需/库存信号）
        fund_card = QFrame()
        fund_card.setObjectName("card")
        fund_lay = QVBoxLayout(fund_card)
        fund_lay.setContentsMargins(8, 6, 8, 6)
        fund_lay.setSpacing(6)
        # 第 9 期界面简化：基本面属进阶分析内容，默认折叠降低首屏信息
        # 过载；功能零删减，点「▸ 展开」即恢复原有全部内容。
        fund_head = QHBoxLayout()
        fund_head.setSpacing(8)
        fund_head.addWidget(self._section_header("基本面关键指标", "#f59e0b"), 1)
        self._fund_toggle = self._make_toggle_btn()
        fund_head.addWidget(self._fund_toggle)
        fund_lay.addLayout(fund_head)
        self._fund_body = QWidget()
        _fb = QVBoxLayout(self._fund_body)
        _fb.setContentsMargins(0, 0, 0, 0)
        _fb.setSpacing(6)
        fund_lay.addWidget(self._fund_body)
        self._fund_toggle.clicked.connect(
            lambda: self._on_toggle_section(self._fund_body, self._fund_toggle, "fund"))

        # 核心摘要：突出「增仓首位 / 减仓首位 / 资金净流入首位 / 净增仓品种数」四项最关键数据
        self._fund_kpi = {}
        fk = QHBoxLayout()
        fk.setSpacing(6)
        for key, label in (
            ("inc", "增仓首位"),
            ("dec", "减仓首位"),
            ("fund", "资金净流入首位"),
            ("net", "净增仓品种"),
        ):
            c = StatCard(label, "--", theme=self._theme, compact=True, value_size=15)
            c.setMinimumHeight(48)
            self._fund_kpi[key] = c
            fk.addWidget(c, 1)
        _fb.addLayout(fk)

        b1 = QWidget()
        b1l = QVBoxLayout(b1)
        b1l.setContentsMargins(0, 0, 0, 0)
        b1l.setSpacing(2)
        self._oi_hdr = QLabel("持仓异动（按 |持仓变%| 排序，点击表头可重排）")
        b1l.addWidget(self._oi_hdr)
        self._oi_time = QLabel("数据更新时间: --:--:--")
        b1l.addWidget(self._oi_time)
        self.oi_tbl = RankTable(
            [
                ("name", "合约", "text"),
                ("category", "板块", "text"),
                ("oi_chg", "持仓变化%", "bar"),
            ],
            theme=self._theme,
        )
        self.oi_tbl.set_tooltip_template(
            "合约: {name}\n板块: {category}\n持仓变化%: {oi_chg:.2f}%\n正值: 增仓 | 负值: 减仓"
        )
        b1l.addWidget(self.oi_tbl)
        b2 = QWidget()
        b2l = QVBoxLayout(b2)
        b2l.setContentsMargins(0, 0, 0, 0)
        b2l.setSpacing(2)
        self._sd_hdr = QLabel("供需 / 库存信号（财经资讯 云端研判）")
        b2l.addWidget(self._sd_hdr)
        self._sd_time = QLabel("数据更新时间: --:--:--")
        b2l.addWidget(self._sd_time)
        # 5 列 -> 4 列：合并「方向 + 研判」为单「信号」列，降低列宽压力、提升信息密度
        # 字段说明：strength=净供需偏向（>0供需紧，<0供应宽松），sample=参考案例
        self.sd_tbl = RankTable(
            [
                ("cat", "板块", "text"),
                ("strength", "净供需%", "bar"),
                ("signal", "信号", "text"),
                ("sample", "参考案例", "text"),
            ],
            theme=self._theme,
        )
        self.sd_tbl.set_tooltip_template(
            "板块: {cat}\n净供需: {strength_txt}\n信号: {signal}\n案例: {sample}"
        )
        b2l.addWidget(self.sd_tbl)
        _fb.addWidget(ResponsiveRow(b1, b2))
        bl.addWidget(fund_card)

        # 防止内容高度不足导致表格被截断（行高36px）——挂在可折叠的
        # 内容容器上，折叠时卡片自然收缩为一行标题高。
        self._fund_body.setMinimumHeight(420)
        self._fund_body.setVisible(False)  # 默认折叠

        # 第五部分：榜单（排名列 + 比例条 + 点击表头排序）
        rank_card = QFrame()
        rank_card.setObjectName("card")
        rank_lay = QVBoxLayout(rank_card)
        rank_lay.setContentsMargins(8, 6, 8, 6)
        rank_lay.setSpacing(6)
        # Period selector + section header
        period_layout = QHBoxLayout()
        period_layout.setSpacing(8)
        self.period_combo = QComboBox()
        self.period_combo.addItems(["日榜", "周榜", "月榜"])
        self.period_combo.setFixedWidth(80)
        self.period_combo.currentIndexChanged.connect(self._on_period_changed)
        period_layout.addWidget(self.period_combo)
        period_layout.addWidget(
            self._section_header("榜单（点击表头可排序，前三名奖牌色）", "#10b981")
        )
        period_layout.addStretch(1)
        # 第 9 期界面简化：四张榜单表默认折叠（进阶内容），周期选择保留
        # 在标题行，展开后立即可见所选周期的数据。
        self._rank_toggle = self._make_toggle_btn()
        period_layout.addWidget(self._rank_toggle)
        rank_lay.addLayout(period_layout)
        self._rank_body = QWidget()
        _rb = QVBoxLayout(self._rank_body)
        _rb.setContentsMargins(0, 0, 0, 0)
        _rb.setSpacing(6)
        rank_lay.addWidget(self._rank_body)
        self._rank_toggle.clicked.connect(
            lambda: self._on_toggle_section(self._rank_body, self._rank_toggle, "rank"))
        self.rank_hint = QLabel()
        self.rank_hint.setObjectName("rank-hint")
        self.rank_hint.setText(
            "领涨 / 领跌 / 资金流向 各取 Top 8 · 板块明细含强弱/资金/品种数 · "
            "点击表头可排序，前三名奖牌色"
        )
        _rb.addWidget(self.rank_hint)
        self.rank_count = QLabel("共显示 0 条")
        _rb.addWidget(self.rank_count)
        g1 = QWidget()
        g1l = QVBoxLayout(g1)
        g1l.setContentsMargins(0, 0, 0, 0)
        g1l.setSpacing(2)
        self._gain_title = self._card_label("领涨 Top 8（涨跌幅正值：上涨，负值：下跌）")
        g1l.addWidget(self._gain_title)
        self.gain_tbl = RankTable(
            [("name", "合约", "text"), ("category", "板块", "text"), ("chg", "涨跌幅%", "bar")],
            theme=self._theme,
        )
        g1l.addWidget(self.gain_tbl)
        self.gain_tbl.set_tooltip_template(
            "合约: {name}\n板块: {category}\n涨跌幅%: {chg:.2f}%\n正值: 上涨 | 负值: 下跌"
        )
        g2 = QWidget()
        g2l = QVBoxLayout(g2)
        g2l.setContentsMargins(0, 0, 0, 0)
        g2l.setSpacing(2)
        self._lag_title = self._card_label("领跌 Top 8（涨跌幅正值：上涨，负值：下跌）")
        g2l.addWidget(self._lag_title)
        self.lag_tbl = RankTable(
            [("name", "合约", "text"), ("category", "板块", "text"), ("chg", "涨跌幅%", "bar")],
            theme=self._theme,
        )
        g2l.addWidget(self.lag_tbl)
        self.lag_tbl.set_tooltip_template(
            "合约: {name}\n板块: {category}\n涨跌幅%: {chg:.2f}%\n正值: 上涨 | 负值: 下跌"
        )
        _rb.addWidget(ResponsiveRow(g1, g2))
        rb1 = QWidget()
        rb1l = QVBoxLayout(rb1)
        rb1l.setContentsMargins(0, 0, 0, 0)
        rb1l.setSpacing(2)
        self._flow_title = self._card_label("资金净流入 Top 8（亿元，正值：流入，负值：流出）")
        rb1l.addWidget(self._flow_title)
        # fund字段：正负表示净流入/净流出
        self.flow_tbl = RankTable(
            [("name", "合约", "text"), ("category", "板块", "text"), ("fund", "净流入(亿)", "bar")],
            theme=self._theme,
        )
        rb1l.addWidget(self.flow_tbl)
        self.flow_tbl.set_tooltip_template(
            "合约: {name}\n板块: {category}\n净流入: {fund:.2f}亿元\n正值: 资金净流入 | 负值: 资金净流出"
        )
        rb2 = QWidget()
        rb2l = QVBoxLayout(rb2)
        rb2l.setContentsMargins(0, 0, 0, 0)
        rb2l.setSpacing(2)
        self._sec_tbl_title = self._card_label("板块明细（平均涨跌 / 资金净流入 / 品种数）")
        rb2l.addWidget(self._sec_tbl_title)
        self.sec_tbl = RankTable(
            [
                ("category", "板块", "text"),
                ("mean_chg", "平均涨跌%", "bar"),
                ("flow", "资金净流入(亿)", "bar"),
                ("count", "涉及品种数", "num"),
            ],
            theme=self._theme,
        )
        rb2l.addWidget(self.sec_tbl)
        self.sec_tbl.set_tooltip_template(
            "板块: {category}\n平均涨跌: {mean_chg:+.2f}%\n资金净流入: {flow:+.1f}亿元\n涉及品种: {count}只"
        )
        _rb.addWidget(ResponsiveRow(rb1, rb2))
        # 防止内容高度不足导致表格被截断（行高36px，前3名奖牌色+TOP8列表）
        self._rank_body.setMinimumHeight(520)
        self._rank_body.setVisible(False)  # 默认折叠

        bl.addWidget(rank_card)

        # 恢复上次会话的展开/收起偏好（无记录时保持默认折叠）
        self._restore_section_states()

        return box

    # ------------------------------------------------------------------
    # 第 9 期界面简化：进阶区块折叠助手
    # ------------------------------------------------------------------
    def _make_toggle_btn(self) -> QPushButton:
        """创建「展开/收起」切换按钮（flat 风格，与强调色标题栏并排）。"""
        btn = QPushButton("▸ 展开")
        btn.setObjectName("collapse-toggle")
        btn.setFlat(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sub = PALETTE.get(self._theme, pal()).get("sub", "#9a9ab0")
        btn.setStyleSheet(f"QPushButton#collapse-toggle {{ color: {sub}; border: none; }}")
        return btn

    def _on_toggle_section(self, body: QWidget, btn: QPushButton, key: str) -> None:
        """切换进阶区块内容显隐，同步按钮文案并持久化到会话状态。

        展开/收起偏好写入 ``session_state.json``（market_overview_sections），
        重启后保持用户上次的阅读布局；session 缺失（测试/独立使用）时
        静默跳过持久化，仅影响本会话。
        """
        vis = not body.isVisible()
        body.setVisible(vis)
        btn.setText("▾ 收起" if vis else "▸ 展开")
        if self.session is not None:
            try:
                st = dict(self.session.get("market_overview_sections", {}) or {})
                st[key] = bool(vis)
                self.session.set("market_overview_sections", st)
            except Exception:  # noqa: BLE001  持久化失败不影响界面行为
                pass

    def _restore_section_states(self) -> None:
        """启动时恢复上次会话的进阶区块展开偏好（默认折叠）。"""
        if self.session is None:
            return
        try:
            st = self.session.get("market_overview_sections", {}) or {}
        except Exception:  # noqa: BLE001
            return
        for body, btn, key in (
            (self._fund_body, self._fund_toggle, "fund"),
            (self._rank_body, self._rank_toggle, "rank"),
        ):
            expanded = bool(st.get(key, False))
            body.setVisible(expanded)
            btn.setText("▾ 收起" if expanded else "▸ 展开")

    # ------------------------------------------------------------------
    # 区块标题栏（强调色 + 粗体）助手
    # ------------------------------------------------------------------
    def _section_header(self, title, accent="#3b82f6", badge=None):
        """带强调色竖条 + 粗体标题的区块标题栏，提升信息层级与扫描效率。

        现复用共享组件 widgets.SectionHeader（强调色竖条 + 粗体标题 + 可选
        徽标），与全应用视觉语言统一；主题色由 BasePage.set_theme 递归下发。
        """
        return SectionHeader(title, accent, badge, theme=self._theme)

    def _card_label(self, text: str) -> QLabel:
        """构建卡片内副标题/说明文字标签。

        统一使用 objectName="card-title" 并在 _style_static 中按主题着色，
        避免依赖全局 QSS `QLabel{color}` —— 全局 QSS 若未生效（如样式表作用域、
        内联样式覆盖等）会让裸 QLabel 回退到系统默认黑色，在深色卡片背景上
        出现「黑底黑字」不可见问题。主题切换时由 _style_static 统一刷新。
        """
        lbl = QLabel(text)
        lbl.setObjectName("card-title")
        lbl.setWordWrap(True)
        return lbl

    def _style_card_titles(self) -> None:
        """按当前主题刷新所有卡片标题（objectName="card-title"）文字颜色。

        必须传入 ``self._theme``，否则 ``pal()`` 会回退模块级全局
        ``THEME="light"``，在 dark 主题下取到浅色主题的近黑文字色
        ``#1f2937``，与深色卡片背景形成「黑底黑字」不可见。
        """
        p = pal(self._theme)
        color = p["text"]
        for lbl in self.findChildren(QLabel):
            if lbl.objectName() == "card-title":
                lbl.setStyleSheet(f"font-size:12px;font-weight:bold;color:{color};")


    def _set_card(self, key, text, color="", direction="", tooltip=""):
        """设置 KPI 卡片数值（兼容 StatCard.set_value）。"""
        c = self._kpi_cards.get(key)
        if not c:
            return
        c.set_value(text, color or pal()["text"], direction=direction, tooltip=tooltip or f"{text}")

    def _style_cards(self):
        """KPI 卡片统一重绘主题（StatCard 自身已处理配色，此处仅兜底刷新）。"""
        for c in self._kpi_cards.values():
            c.set_theme(self._theme)

    # ------------------------------------------------------------------
    # 区块五：财经资讯 + 资讯智能解读
    # ------------------------------------------------------------------
    def _build_news(self) -> QFrame:
        """构建news。

        返回:
            QFrame"""
        box = QFrame()
        box.setObjectName("card")
        bl = QVBoxLayout(box)
        bl.setContentsMargins(10, 8, 10, 8)
        bl.setSpacing(8)

        ctl = QHBoxLayout()
        ctl.addWidget(self._section_header("财经资讯 + AI智能解读", "#8b5cf6"))
        self.news_status = QLabel("页面打开自动生成 云端研判；也可点击「KP资讯解读」手动刷新")
        self.news_status.setObjectName("hint")
        ctl.addWidget(self.news_status, 1)
        # M4-09：资讯抓取进度条 + 取消按钮
        self.news_prog = QProgressBar()
        self.news_prog.setRange(0, 100)
        self.news_prog.setValue(0)
        self.news_prog.setVisible(False)
        self.news_prog.setMaximumWidth(180)
        self.news_prog.setMaximumHeight(14)
        ctl.addWidget(self.news_prog)
        self.news_stop_btn = QPushButton("取消")
        self.news_stop_btn.setObjectName("secondary")
        self.news_stop_btn.setEnabled(False)
        self.news_stop_btn.setToolTip("取消当前资讯抓取（已完成的源仍会展示）")
        self.news_stop_btn.clicked.connect(self._stop_news)
        ctl.addWidget(self.news_stop_btn)
        bl.addLayout(ctl)

        # 精简研判摘要：直接呈现「由财经资讯推导出的结果 / 趋势」，不再罗列新闻列表
        self.news_summary = QLabel("正在解读全市场财经资讯，推导多空趋势与核心驱动，请稍候…")
        self.news_summary.setObjectName("news-summary")
        self.news_summary.setWordWrap(True)
        self.news_summary.setMinimumHeight(96)
        bl.addWidget(self.news_summary)

        # 云端研判：双 Tab 深度扩展（综合研判 + 技术面解读）
        self.ai_tabs = QTabWidget()
        self.ai_tabs.setObjectName("news-ai-tabs")
        self.ai_view = QTextEdit()  # Tab1：AI 综合研判（市场趋势 + 多空对比 + 预测）
        self.ai_view.setReadOnly(True)
        self.ai_view.setMinimumHeight(420)
        self.ai_view.setHtml(
            "<div style='font-size:13px;color:%s;line-height:1.5'>"
            "AI 综合研判将在页面打开后自动生成，请稍候…</div>" % pal()["sub"]
        )
        self.tech_view = QTextEdit()  # Tab2：技术面解读（当前品种 均线/MACD/布林/支撑阻力）
        self.tech_view.setReadOnly(True)
        self.tech_view.setMinimumHeight(420)
        self.tech_view.setHtml(
            "<div style='font-size:13px;color:%s;line-height:1.5'>"
            "选择合约后将自动生成该品种的技术面解读，请稍候…</div>" % pal()["sub"]
        )
        self.ai_tabs.addTab(self.ai_view, "🧠 AI 综合研判")
        self.ai_tabs.addTab(self.tech_view, "📐 技术面解读")
        bl.addWidget(self.ai_tabs, 1)
        return box

    # ==================================================================
    # 交互
    # ==================================================================
    def _on_symbol(self, i):
        """处理on合约代码。

        参数:
            i"""
        self.cur_symbol = self.sym_cb.itemData(i)
        self.selection_changed.emit(self.cur_symbol, self.cur_period)
        self._refresh_quote()
        self._refresh_tech()
        # 第 2 期 P0-3：切品种后刷新主力合约卡片（后台线程，seq 丢弃过期结果）
        self._refresh_dominant_async()

    def _on_period(self, i):
        """处理on周期。

        参数:
            i"""
        self.cur_period = self.per_cb.itemData(i)
        self.selection_changed.emit(self.cur_symbol, self.cur_period)
        self._refresh_quote()
        # 阶段 3：切周期不再在主线程串行抓全市场行情（原实现会假死数秒）
        self._refresh_all_async()
        self._refresh_tech()

    def _on_cat(self, i):
        """处理oncat。

        参数:
            i"""
        self.cur_cat = self.cat_cb.currentText()
        self._refresh_all_async()

    def _toggle_live(self):
        """切换live。"""
        if not self._live:
            self.mdm.start_live(self.cur_symbol, self.cur_period, 1000)
            self.mdm.bar_arrived.connect(self._on_live)
            self._live = True
            self.live_btn.setText("停止实时")
            self.live_btn.setObjectName("danger")
        else:
            self.mdm.stop_live(self.cur_symbol)
            try:
                self.mdm.bar_arrived.disconnect(self._on_live)
            except Exception:
                pass
            self._live = False
            self.live_btn.setText("启动实时")
            self.live_btn.setObjectName("secondary")
        self.live_btn.setStyleSheet("")

    def _on_live(self, bar):
        """处理onlive。

        参数:
            bar"""
        if bar.get("symbol") == self.cur_symbol:
            self._refresh_quote()

    def _refresh_all(self):
        """刷新all。"""
        self._refresh_quote()
        self._refresh_watch()
        self._refresh_pano()
        # 第 2 期 P0-3：主力合约卡片（后台线程；同一品种 300s 内命中缓存）
        self._refresh_dominant_async()

    # ------------------------------------------------------------------
    # 第 2 期 P0-3：主力合约卡片（后台取数 + 诚实呈现）
    # ------------------------------------------------------------------
    def _refresh_dominant_async(self, force: bool = False) -> None:
        """后台线程取「当前品种真实主力合约」，禁止阻塞 UI。

        痛点：确定主力合约需要抓取同品种多个月份合约（单次 8~45 个请求，
        受令牌桶 1 req/s 约束），若在主线程执行会直接假死。这里全部放到
        Worker，回主线程只更新标签；切品种时用递增 seq 丢弃过期结果，
        避免「先发的慢请求覆盖后发的新品种」。

        数据不足/失败时只显示「不可用 + 原因」，不合成、不近似。
        """
        product = str(self.cur_symbol or "").split(".")[0]
        if not product:
            return
        if self._dom_loading and self._dom_key == product and not force:
            return
        self._dom_loading = True
        self._dom_key = product
        self._dom_seq += 1
        seq = self._dom_seq
        feed = self.mdm.feed
        self.dom_code.setText("…")
        self.dom_sub.setText(f"正在后台加载 {product} 真实主力合约（多合约链约需数秒）")
        self.dom_state.setText("")
        self.dom_roll.setText("换月：加载中…")
        self.dom_prov.setText("数据来源：加载中…")

        def work():
            """Worker：只做 IO + 计算，不触碰任何 UI 对象。"""
            from futures_quant.data.dominant_chain import (
                DominantChainError,
                dominant_quote,
            )

            try:
                return dominant_quote(product, feed)
            except DominantChainError as exc:
                return {"ok": False, "product": product, "reason": str(exc)}

        def done(data):
            """主线程：仅采纳最后一次请求的结果。"""
            if seq != self._dom_seq:
                return
            self._dom_loading = False
            self._render_dominant(data)

        def failed(msg):
            """主线程：异常路径给出可行动原因。"""
            if seq != self._dom_seq:
                return
            self._dom_loading = False
            self._render_dominant({"ok": False, "product": product, "reason": f"加载失败：{msg}"})

        self._run_worker(work, done, failed)

    def _render_dominant(self, data: dict) -> None:
        """把主力合约快照渲染到卡片（不可用时显示原因，绝不显示编造值）。"""
        p = pal()
        if not isinstance(data, dict) or not data.get("ok"):
            reason = (data or {}).get("reason") or "原因未提供"
            self.dom_code.setText("不可用")
            self.dom_sub.setText("")
            self.dom_state.setText(f"⚠ {reason}（不合成、不用自然月近似替代）")
            self.dom_state.setStyleSheet(f"font-size:11px;color:{p['down']};")
            for card in self.dom_chips.values():
                card.set_value("--", p["sub"])
            self.dom_roll.setText("换月：不可用")
            self.dom_prov.setText("数据来源：不可用")
            return

        d = data.get("dominant") or {}
        contract = d.get("contract") or "—"
        self.dom_code.setText(contract)
        self.dom_sub.setText(
            f"交割 {d.get('delivery', '—')} · 近月 {data.get('near') or '—'}"
            f" · 次近月 {data.get('next') or '—'}"
        )
        self.dom_state.setText("")

        chg = float(d.get("chg") or 0.0)
        pct = float(d.get("chg_pct") or 0.0)
        color = p["up"] if chg > 0 else (p["down"] if chg < 0 else p["sub"])
        self.dom_chips["last"].set_value(f"{float(d.get('last') or 0):,.0f}", p["text"])
        self.dom_chips["chg"].set_value(
            f"{chg:+.0f} ({pct:+.2f}%)",
            color,
            direction=("up" if chg > 0 else "down" if chg < 0 else "flat"),
        )
        self.dom_chips["vol"].set_value(_fmt_lots(d.get("volume")), p["text"])
        self.dom_chips["oi"].set_value(_fmt_lots(d.get("open_interest")), p["text"])
        settle = d.get("settle")
        if settle is None:
            self.dom_chips["settle"].set_value("源未提供", p["sub"])
        else:
            self.dom_chips["settle"].set_value(f"{float(settle):,.0f}", p["text"])

        roll = data.get("roll") or {}
        if roll.get("last_roll_date"):
            self.dom_roll.setText(
                f"换月：最近换月 {roll['last_roll_date']}"
                f"（{roll.get('from') or '?'}→{roll.get('to') or '?'}，"
                f"已持有 {roll.get('days_since')} 个交易日）；"
                f"{roll.get('next_roll_hint') or ''}"
            )
        else:
            self.dom_roll.setText(f"换月：链内未识别到换月事件；{roll.get('next_roll_hint') or ''}")

        as_of = data.get("as_of")
        as_of_txt = str(as_of)[:16] if as_of is not None else "—"
        chain = data.get("chain") or {}
        stale = " · 陈旧数据" if data.get("is_stale") else ""
        warn = "；".join(data.get("warnings") or [])
        self.dom_prov.setText(
            f"数据来源：{data.get('data_source', 'unknown')} · 最新 {as_of_txt}{stale}"
            f" ｜ 链：{chain.get('contracts_used', 0)} 个合约"
            f"（缺 {chain.get('contracts_missing', 0)} 个，{chain.get('elapsed_s', 0)}s）"
            + (f" ｜ {warn}" if warn else "")
        )

    def _refresh_all_async(self) -> None:
        """阶段 3：手动刷新 / 切周期 / 切板块时，把全景计算移出主线程。

        痛点：``_refresh_all`` 内的 ``_ensure_panorama`` 会对全市场品种串行
        发起 HTTP（令牌桶默认 1 req/s），主线程被占住数秒，点击「刷新」或
        切换周期时界面假死。这里先用 Worker 预计算当前周期全景并写入缓存，
        回主线程后 ``_refresh_all`` 只命中缓存刷 UI（与首屏白屏修复同一思路）。
        """
        if self._pano_loading:
            # 已有加载在跑：记录待补刷，避免重复发起并发的全市场请求
            self._pano_pending = True
            return
        self._pano_loading = True
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.setText("刷新中…")
        period, cat = self.cur_period, self.cur_cat

        def work():
            """Worker：仅计算，不触碰任何 UI。"""
            return self.mdm.compute_panorama(period)

        def done(pan):
            """主线程：写入缓存后快速刷新 UI。"""
            self._pano_loading = False
            self.refresh_btn.setEnabled(True)
            self.refresh_btn.setText("刷新")
            if pan is not None and not pan.empty:
                # 计算与板块无关：同时写入请求时 key 和当前 key，切板块不再重算
                self._put_panorama(pan, key=(period, cat))
                if period == self.cur_period:
                    self._put_panorama(pan, key=(self.cur_period, self.cur_cat))
                    self._refresh_all()
                else:
                    self._pano_pending = True
            else:
                self._update_prov_badge(
                    "unknown", False, True, None, "全景行情为空，请检查数据源连接"
                )
            if self._pano_pending:
                self._pano_pending = False
                self._refresh_all_async()

        def err(msg):
            """主线程：失败降级，保留旧数据并提示可行动原因。"""
            self._pano_loading = False
            self.refresh_btn.setEnabled(True)
            self.refresh_btn.setText("刷新")
            self._update_prov_badge("unknown", False, True, None, f"全景刷新失败：{msg}")
            if self._pano_pending:
                self._pano_pending = False
                self._refresh_all_async()

        self._run_worker(work, done, on_err=err)

    # ------------------------------------------------------------------
    # 一键导出：当前全景快照（盘口 + 市场全局 KPI + 六榜单 -> CSV）
    # ------------------------------------------------------------------
    def _on_export_all(self) -> None:
        """导出全部：弹出文件夹选择框后落盘快照。"""
        folder = QFileDialog.getExistingDirectory(self, "选择导出文件夹", os.path.expanduser("~"))
        if not folder:
            return
        n = self._export_snapshot(folder)
        self._export_btn.setText(f"✓ 已导出 {n} 个文件")
        self._schedule_once(2000, lambda: self._export_btn.setText("⬇ 导出全部榜单 CSV"))

    def _export_snapshot(self, folder: str) -> int:
        """把当前全景（盘口 + 市场全局 KPI + 六榜单）导出为单个 zip 归档。

        归档名自动按日期时间命名：行情全景_YYYYMMDD_HHMMSS.zip，
        内含 8 个 CSV（utf-8-sig），临时落盘目录在打包后清理。

        参数:
            folder: 目标文件夹（zip 写入此处）
        返回:
            归档内 CSV 文件数量"""
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        tmp = tempfile.mkdtemp(prefix="qv_snap_")
        try:
            count = self._write_snapshot_csvs(tmp)
            zip_path = os.path.join(folder, f"行情全景_{stamp}.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fn in sorted(os.listdir(tmp)):
                    zf.write(os.path.join(tmp, fn), arcname=fn)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return count

    def _write_snapshot_csvs(self, folder: str) -> int:
        """把当前全景写入 folder 下的 8 个 CSV（utf-8-sig）。返回文件数。"""
        os.makedirs(folder, exist_ok=True)
        count = 0
        # 六榜单
        rank_map = [
            ("领涨榜", self.gain_tbl),
            ("领跌榜", self.lag_tbl),
            ("资金流向榜", self.flow_tbl),
            ("板块明细", self.sec_tbl),
            ("持仓异动", self.oi_tbl),
            ("供需库存信号", self.sd_tbl),
        ]
        for label, tbl in rank_map:
            if tbl is None:
                continue
            path = os.path.join(folder, f"行情全景_{label}.csv")
            tbl._export_csv(path)
            count += 1
        # 盘口快照
        qp = os.path.join(folder, "行情全景_盘口快照.csv")
        with open(qp, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["指标", "数值", "单位"])
            for key in ("last", "chg", "pct", "vol", "oi", "fund"):
                c = self.chips.get(key)
                if c:
                    w.writerow([c._lab.text(), c._val.text(), c._unit.text()])
            w.writerow(["行情更新", self.quote_time.text(), ""])
        count += 1
        # 市场全局 KPI
        kp = os.path.join(folder, "行情全景_市场全局KPI.csv")
        with open(kp, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["指标", "数值"])
            for c in self._kpi_cards.values():
                w.writerow([c._lab.text(), c._val.text()])
        count += 1
        return count

    # ------------------------------------------------------------------
    # 自动加载：页面首次显示（行情全景为默认首页，启动即触发）时，
    # 自动拉取一次多源财经资讯 + 云端研判 + 供需信号，无需手动点击。
    # ------------------------------------------------------------------
    def showEvent(self, event):
        """显示事件。

        参数:
            event"""
        super().showEvent(event)
        # UX-71: 延迟设置 Tab 顺序（确保布局完成后再建立焦点链）
        self._schedule_once(0, self._setup_tab_order)
        # 首次显示：延迟加载全景（行情 + 速览 + 自选列表），避免构造期间阻塞主线程
        if not self._pano_lazy:
            self._pano_lazy = True
            # 白屏修复：改走 _lazy_refresh_all（网络预热在 Worker，主线程只刷 UI）
            self._schedule_once(100, self._lazy_refresh_all)
        if not self._news_autoloaded:
            self._news_autoloaded = True
            self.news_status.setText("正在自动获取全市场资讯与 云端研判…")
            # 延迟 600ms，待布局稳定后再发起网络请求，避免首帧卡顿
            self._schedule_once(600, self._run_news)
        elif (time.time() - getattr(self, "_news_last_ts", 0.0)) > 300:
            # M5-07②：非首次进入 —— 距上次抓取 >5min 才自动刷新；
            # 5min 内切回页面不重复抓取（验收：3 分钟内重复进首页只发 1 次）
            self._run_news()

    def _lazy_refresh_all(self) -> None:
        """首次全景刷新（白屏根治）：网络预热走 Worker，主线程只刷 UI。

        背景（启动白屏真因）：
            原实现在 ``showEvent`` 里 ``QTimer.singleShot(100, self._refresh_all)``，
            而 ``_refresh_all`` → ``_refresh_watch`` → ``_ensure_panorama`` →
            ``mdm.compute_panorama`` 会在**主线程**对全市场品种逐个发起 HTTP
            请求；请求经 ``http_client`` 令牌桶限流（默认 1 req/s）串行排队，
            主线程被长时间占住 → Qt 事件循环无法重绘窗口 → 表现为「启动后白屏」。

        修复：
            1) Worker 线程执行网络密集的「预热」（全景 + 盘口），结果回填
               ``_pano_cache``（5s 缓存）；
            2) 预热完成后回主线程调 ``_refresh_all``，此时 ``_ensure_panorama``
               命中缓存、不再发起网络，UI 快速刷新。

        功能与最终界面结果完全不变，仅把耗时网络移出主线程。
        """

        def _warm():
            """Worker 线程：预热网络数据（绝不触碰 UI 控件）。"""
            try:
                self._ensure_panorama()
            except Exception:
                pass
            try:
                self.mdm.get_quote(self.cur_symbol, self.cur_period)
            except Exception:
                pass
            return True

        def _done(_r=None):
            """主线程：命中缓存刷新 UI。"""
            try:
                self._refresh_all()
            except Exception:
                pass

        # 失败也要走 UI 刷新（降级为空表/空态，不再白屏）
        self._run_worker(_warm, _done, on_err=lambda _e: _done())

    # ==================================================================
    # 数据加载
    # ==================================================================
    def _refresh_quote(self):
        """实时行情：盘口快照（按涨跌着色 + ▲▼ 箭头）。K 线图已移除，
        行情好坏改由上方四状态灯 + 盘口色彩直观呈现。"""
        q = self.mdm.get_quote(self.cur_symbol, self.cur_period)
        if not q:
            return
        upc = pal()["up"] if q["chg"] >= 0 else pal()["down"]
        arrow = "▲" if q["chg"] >= 0 else "▼"
        self.chips["last"].set_value(f"{q['last']:,.1f}", pal()["text"])
        self.chips["chg"].set_value(f"{arrow} {q['chg']:+.1f}", upc)
        self.chips["pct"].set_value(f"{arrow} {q['chg_pct']:+.2f}%", upc)
        # 成交量 / 持仓量：自动 万/亿手 单位，数值色用文本色（精准可读，不再灰显）
        v_num, v_unit = _fmt_hands(q["volume"])
        self.chips["vol"].set_value(v_num, pal()["text"])
        self.chips["vol"].set_unit(v_unit)
        o_num, o_unit = _fmt_hands(q["open_interest"])
        self.chips["oi"].set_value(o_num, pal()["text"])
        self.chips["oi"].set_unit(o_unit)
        # 资金流：带方向副提示
        f_num, f_unit = _fmt_yi(q["fund_flow"])
        fcol = pal()["up"] if q["fund_flow"] >= 0 else pal()["down"]
        self.chips["fund"].set_value(f_num, fcol)
        self.chips["fund"].set_unit(f_unit)
        self.chips["fund"].set_sub("净流入" if q["fund_flow"] >= 0 else "净流出")
        # 更新时间戳（高亮提示数据已刷新）
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.quote_time.setText(f"行情更新：{ts} · {self.cur_symbol}")
        self.quote_time.setStyleSheet(f"color:{pal()['accent']};font-size:12px;font-weight:bold;")
        self._update_prov_badge(
            q.get("data_source", "unknown"),
            q.get("is_synthetic", False),
            q.get("is_stale", False),
            q.get("as_of"),
            q.get("note", ""),
        )

    def _update_prov_badge(self, source, is_synthetic, is_stale, as_of, note):
        """更新常驻数据源水印：合成/陈旧时用警示色。"""
        try:
            txt = provenance_text(source, bool(is_synthetic), bool(is_stale), as_of, note)
            self.prov_badge.setText(f"数据来源：{txt}")
            warn = bool(is_synthetic) or bool(is_stale)
            color = pal()["down"] if warn else pal()["sub"]
            weight = "bold" if warn else "normal"
            self.prov_badge.setStyleSheet(
                f"font-size:12px;padding:2px 6px;color:{color};font-weight:{weight};"
            )
        except Exception:  # noqa: BLE001 - 水印失败不影响行情展示
            pass

    # M4-10：全景 compute_panorama 缓存（5s 有效期）
    _PANO_CACHE_TTL = 5.0

    def _get_panorama(self) -> pd.DataFrame | None:
        """获取全景 DataFrame，走 5s 缓存（M4-10 避免重复计算）。

        优先命中缓存；若缓存缺失或已过期，调用方应主动刷新缓存。
        参数:
            period: 周期

        返回:
            pd.DataFrame | None
        """
        period = self.cur_period
        key = (period, self.cur_cat)
        ts = self._pano_cache_ts.get(key, 0.0)
        # 缓存有效窗口：创建时间 ts >= 当前时间 - TTL（即距创建 ≤ TTL 秒）
        if key in self._pano_cache and ts >= time.time() - self._PANO_CACHE_TTL:
            return self._pano_cache[key]
        # 无缓存或已过期：返回 None 由调用方计算并回填
        return None

    def _put_panorama(self, pan: pd.DataFrame, key=None) -> None:
        """写入全景缓存（M4-10：compute_panorama 结果落缓存，后续 5s 内复用）。

        参数:
            pan: compute_panorama 返回的全市场 DataFrame
            key: 可选的缓存键（后台线程计算完成后回填历史周期时使用）
        """
        period = self.cur_period
        key = key or (period, self.cur_cat)
        self._pano_cache[key] = pan
        self._pano_cache_ts[key] = time.time()

    def _ensure_panorama(self) -> "pd.DataFrame":
        """获取全景 DataFrame（M4-10③ 统一入口）：优先读 5s 缓存；
        缺失/过期则 compute 并回填，返回结果。

        消除 ``_refresh_all`` 中 ``_refresh_watch``（读缓存）先于
        ``_refresh_pano``（填缓存）的顺序依赖：首个调用方触发计算并缓存，
        后续调用方复用同批结果，避免重复 compute。返回可能为空 DataFrame
        （计算失败时），不返回 None。
        """
        pan = self._get_panorama()
        if pan is None or pan.empty:
            pan = self.mdm.compute_panorama(self.cur_period)
            if pan is not None and not pan.empty:
                self._put_panorama(pan)
        return pan if pan is not None else pd.DataFrame()

    def _refresh_watch(self) -> None:
        """全市场速览表（按涨跌幅排序）。

        M4-10：全景 compute_panorama 结果 5s 缓存，避免重复计算重复行情。
        """
        pan = self._ensure_panorama()
        if pan is None or pan.empty:
            return
        # 受板块筛选影响
        pan = pan if self.cur_cat == "全部" else pan[pan["category"] == self.cur_cat]
        self.watch.setRowCount(len(pan))
        for i, (_, r) in enumerate(pan.iterrows()):
            self.watch.setItem(i, 0, QTableWidgetItem(r["name"]))
            self.watch.setItem(i, 1, QTableWidgetItem(f"{r['last']:,.1f}"))
            pct = QTableWidgetItem(f"{r['chg_pct']:+.2f}")
            color_pnl(pct, r["chg_pct"])
            self.watch.setItem(i, 2, pct)
            self.watch.setItem(i, 3, QTableWidgetItem(f"{r['vol_ratio']:,.2f}"))
            oi = QTableWidgetItem(f"{r['oi_chg']:+.2f}")
            color_pnl(oi, r["oi_chg"])
            self.watch.setItem(i, 4, oi)
            ff = QTableWidgetItem(f"{r['fund_flow']:+.2f}")
            color_pnl(ff, r["fund_flow"])
            self.watch.setItem(i, 5, ff)
        # M4-08：DataGrid 自带行号隐藏 / 行高 / 隔行底色与空态，无需再 prepare_table

    def _refresh_pano(self):
        """市场全局 + 持仓异动 + 榜单 + 板块明细。

        M4-10：全景 compute_panorama 结果 5s 缓存，避免重复计算重复行情；
        仅当缓存过期（>5s）或主动刷新（手动「刷新」）时重新计算。
        """
        p = pal()
        # M4-10③：统一走 _ensure_panorama（优先 5s 缓存；缺失则 compute 回填）
        pan = self._ensure_panorama()
        if pan is None or pan.empty:
            return
        # 阶段 0：全景表来源水印（含合成/陈旧品种提示）
        attrs = getattr(pan, "attrs", {}) or {}
        self._update_prov_badge(
            attrs.get("data_source", "unknown"),
            attrs.get("is_synthetic", False),
            attrs.get("is_stale", False),
            attrs.get("as_of"),
            attrs.get("note", ""),
        )
        pan_all = pan
        pan = pan_all if self.cur_cat == "全部" else pan_all[pan_all["category"] == self.cur_cat]

        up = int((pan_all["chg_pct"] > 0).sum())
        down = int((pan_all["chg_pct"] < 0).sum())
        flat = int(len(pan_all) - up - down)
        total = len(pan_all)
        breadth = (up / total) if total else 0.0
        net_flow = float(pan_all["fund_flow"].sum())
        avg = float(pan_all["chg_pct"].mean())

        # KPI 英雄条
        self._set_card(
            "up", str(up), pal()["up"], direction="up", tooltip=f"上涨 {up} 家 · 共 {total} 品种"
        )
        self._set_card(
            "down",
            str(down),
            pal()["down"],
            direction="down",
            tooltip=f"下跌 {down} 家 · 共 {total} 品种",
        )
        self._set_card("flat", str(flat), pal()["sub"], direction="flat", tooltip=f"平盘 {flat} 家")
        self._set_card(
            "breadth",
            f"{breadth*100:.0f}%",
            (
                f"{p['up']}"
                if breadth >= 0.5
                else (f"{p['accent2']}" if breadth >= 0.4 else f"{p['down']}")
            ),
            direction=("up" if breadth >= 0.45 else "down" if breadth < 0.4 else "flat"),
            tooltip=f"市场广度 {breadth*100:.0f}%（上涨占比）",
        )
        self._set_card(
            "flow",
            f"{net_flow:+.1f}亿",
            f"{p['up']}" if net_flow >= 0 else f"{p['down']}",
            direction=("up" if net_flow >= 0 else "down"),
            tooltip=f"全市场资金净{(net_flow >= 0 and '流入' or '流出')} {net_flow:+.1f}亿",
        )
        self._set_card(
            "avg",
            f"{avg:+.2f}%",
            f"{p['up']}" if avg >= 0 else f"{p['down']}",
            direction=("up" if avg >= 0 else "down"),
            tooltip=f"全品种平均涨跌 {avg:+.2f}%",
        )
        grp = pan_all.groupby("category")["chg_pct"].mean().sort_values(ascending=False)
        lead = grp.index[0] if len(grp) else "—"
        lag = grp.index[-1] if len(grp) else "—"
        self._set_card("lead", lead, p["up"], direction="up", tooltip=f"领涨板块：{lead}")
        self._set_card("lag", lag, p["down"], direction="down", tooltip=f"领跌板块：{lag}")
        self.temp_bar.set_pct(breadth)
        temp = (
            "偏热"
            if breadth >= 0.55
            else "中性偏暖" if breadth >= 0.45 else "中性" if breadth >= 0.4 else "偏冷"
        )
        self.temp_lbl.setText(f"广度 {breadth*100:.0f}% · {temp}")

        # 实时行情四状态灯（强弱 / 涨跌家数 / 资金）
        # 依据 StatusTile._tip_text() 与 _level_color_hex() 实现三色一体视反馈
        self._market_ctx = dict(
            up=up,
            down=down,
            flat=flat,
            total=total,
            breadth=breadth,
            net_flow=net_flow,
            avg=avg,
            lead=lead,
            lag=lag,
            temp=temp,
        )
        if breadth >= 0.55:
            self.tile_strength.set_status(
                "good", "普涨 ▲", "行情向好"
            )
        elif breadth >= 0.45:
            self.tile_strength.set_status(
                "neutral", "偏暖", "市场观望"
            )
        elif breadth >= 0.4:
            self.tile_strength.set_status(
                "neutral", "中性", "市场观望"
            )
        else:
            self.tile_strength.set_status(
                "bad", "偏冷 ▼", "行情偏弱"
            )
        a_level = "good" if up >= down else ("bad" if up < down else "neutral")
        self.tile_adv.set_status(a_level, f"{up}↑ / {down}↓", f"平盘 {flat} 家 · 共 {total} 个品种")
        f_level = "good" if net_flow >= 0 else "bad"
        f_num, f_unit = _fmt_yi(net_flow)
        self.tile_fund.set_status(
            f_level, f"{f_num}{f_unit}", "全市场资金净流入" if net_flow >= 0 else "全市场资金净流出"
        )
        # 情绪灯：依据 breadth 临界点与 temp 给出语义提示
        if breadth >= 0.55:
            self.tile_sent.set_status("good", "活跃", "行情向好")
        elif breadth >= 0.45:
            self.tile_sent.set_status("neutral", "观望", "市场观望")
        else:
            self.tile_sent.set_status("bad", "清淡", "行情偏弱")

        # 涨跌分布（单行横向三段条 + 扩展明细）
        def pct(n):
            """处理pct。

            参数:
                n"""
            return (n / total * 100) if total else 0.0

        p = pal()
        # 三段条：按家数比例分配水平 stretch，段内显示百分比
        bg_lay = self.breadth_gauge.layout()
        bg_lay.setStretch(0, max(up, 1))
        bg_lay.setStretch(1, max(flat, 1))
        bg_lay.setStretch(2, max(down, 1))
        self._bg_up.setText(f"▲ {pct(up):.0f}%")
        self._bg_flat.setText(f"— {pct(flat):.0f}%")
        self._bg_down.setText(f"▼ {pct(down):.0f}%")
        # 单行明细文字
        self.breadth_label.setText(
            f"<span style='color:{p['up']};font-weight:bold;font-size:13px;'>▲ 上涨 {up} 家"
            f" ({pct(up):.1f}%)</span>　"
            f"<span style='color:{p['sub']};font-weight:bold;font-size:13px;'>— 平盘 {flat} 家"
            f" ({pct(flat):.1f}%)</span>　"
            f"<span style='color:{p['down']};font-weight:bold;font-size:13px;'>▼ 下跌 {down} 家"
            f" ({pct(down):.1f}%)</span>　"
            f"<span style='color:{p['text']};font-size:12px;'>共 {total} 品种"
            f" · 广度 {breadth*100:.0f}%</span>"
        )
        # 扩展统计：中位数、标准差
        median_chg = float(pan["chg_pct"].median()) if not pan.empty else 0.0
        std_chg = float(pan["chg_pct"].std()) if len(pan) > 1 else 0.0
        self.breadth_ext_lbl.setText(
            f"<span style='color:{p['sub']};font-size:11px;'>"
            f"中位数涨跌 {median_chg:+.2f}% · 标准差 {std_chg:.2f}% · "
            f"最大涨幅 {pan['chg_pct'].max():+.2f}% · 最大跌幅 {pan['chg_pct'].min():+.2f}%</span>"
        )

        # 板块强度图（改为单行横向显示）
        agg = (
            pan_all.groupby("category")
            .agg(
                mean_chg=("chg_pct", "mean"),
                sum_flow=("fund_flow", "sum"),
                count=("chg_pct", "count"),
            )
            .reset_index()
            .sort_values("mean_chg", ascending=False)
        )
        cats = agg["category"].tolist()
        n = len(cats)
        # 清空旧布局
        while self.sector_lay.count():
            child = self.sector_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        # 横向展示每个板块（使用 cat 而非枚举索引 i）
        p = pal()
        for idx, cat in enumerate(cats):
            row = agg[agg["category"] == cat].iloc[0]
            chg = row["mean_chg"]
            flow = row["sum_flow"]
            cnt = int(row["count"])
            # 板块名称标签
            name_lbl = QLabel(cat)
            name_lbl.setStyleSheet(f"font-size:13px;font-weight:bold;color:{p['text']};")
            self.sector_lay.addWidget(name_lbl)
            chg_color = p["up"] if chg >= 0 else p["down"]
            chg_lbl = QLabel(f"{chg:+.2f}%")
            chg_lbl.setStyleSheet(
                f"font-size:14px;font-weight:bold;color:{chg_color};background:{p['card']};"
                f"padding:2px 8px;border-radius:4px;"
            )
            # 资金流标签
            flow_lbl = QLabel(f"{flow:+.1f}亿")
            flow_lbl.setStyleSheet(
                f"font-size:12px;color:{p['sub']};background:{p['card']};"
                f"padding:2px 6px;border-radius:4px;"
            )
            self.sector_lay.addWidget(flow_lbl)
            # 品种数标签
            cnt_lbl = QLabel(f"{cnt}只")
            cnt_lbl.setStyleSheet(
                f"font-size:12px;color:{p['sub']};background:{p['card']};"
                f"padding:2px 6px;border-radius:4px;"
            )
            self.sector_lay.addWidget(cnt_lbl)
            # 分隔线（最后一个板块后不加分隔）
            if idx < n - 1:
                sep = QLabel("│")
                sep.setStyleSheet(f"color:{p['border']};font-size:15px;")
                self.sector_lay.addWidget(sep)

        # 持仓异动（全市场，按 |oi_chg| 排序 Top 10）
        oi_sorted = (
            pan_all.assign(abs_oi=pan_all["oi_chg"].abs())
            .sort_values("abs_oi", ascending=False)
            .head(10)
        )
        self.oi_tbl.set_rows(
            [
                {"name": r["name"], "category": r["category"], "oi_chg": float(r["oi_chg"])}
                for _, r in oi_sorted.iterrows()
            ]
        )

        # 基本面核心摘要：增仓首位 / 减仓首位 / 资金净流入首位 / 净增仓品种数（突出核心数据）
        if not pan_all.empty:
            inc_top = pan_all.loc[pan_all["oi_chg"].idxmax()]
            dec_top = pan_all.loc[pan_all["oi_chg"].idxmin()]
            fund_top = pan_all.loc[pan_all["fund_flow"].idxmax()]
            n_inc = int((pan_all["oi_chg"] > 0).sum())
            n_dec = int((pan_all["oi_chg"] < 0).sum())
            self._fund_kpi["inc"].set_value(
                f"{inc_top['name']}",
                pal()["up"],
                direction="up",
                tooltip=f"增仓首位：{inc_top['name']} · 持仓变化 {inc_top['oi_chg']:+.2f}%",
            )
            self._fund_kpi["inc"].set_sub(f"持仓 {inc_top['oi_chg']:+.2f}%")
            self._fund_kpi["dec"].set_value(
                f"{dec_top['name']}",
                pal()["down"],
                direction="down",
                tooltip=f"减仓首位：{dec_top['name']} · 持仓变化 {dec_top['oi_chg']:+.2f}%",
            )
            self._fund_kpi["dec"].set_sub(f"持仓 {dec_top['oi_chg']:+.2f}%")
            fund_dir = "up" if fund_top["fund_flow"] >= 0 else "down"
            self._fund_kpi["fund"].set_value(
                f"{fund_top['name']}",
                pal()["up"] if fund_top["fund_flow"] >= 0 else pal()["down"],
                direction=fund_dir,
                tooltip=f"资金净流入首位：{fund_top['name']} · 资金 {fund_top['fund_flow']:+.1f}亿",
            )
            self._fund_kpi["fund"].set_sub(f"资金 {fund_top['fund_flow']:+.1f}亿")
            net_dir = "up" if n_inc >= n_dec else "down"
            self._fund_kpi["net"].set_value(
                f"{n_inc}",
                pal()["text"],
                direction=net_dir,
                tooltip=f"净增仓品种 {n_inc} 个 / 净减仓 {n_dec} 个",
            )
            self._fund_kpi["net"].set_sub(f"增 {n_inc} · 减 {n_dec} 品种")

        # 子表实时条数标注（提升信息密度）
        self._oi_hdr.setText(f"持仓异动（{len(oi_sorted)} 条 · 按 |持仓变%| 排序，点击表头可重排）")
        # 榜单范围提示随板块筛选联动
        scope = "全市场" if self.cur_cat == "全部" else self.cur_cat
        self.rank_hint.setText(
            f"范围：{scope} · 领涨/领跌/资金流 各 Top 8 · 板块明细 {len(agg)} 板块 · "
            f"点击表头可排序（前三名奖牌色）"
        )

        # 板块明细
        rows_sec = [
            {
                "category": r["category"],
                "mean_chg": float(r["mean_chg"]),
                "flow": float(r["sum_flow"]),
                "count": int(r["count"]),
            }
            for _, r in agg.iterrows()
        ]
        self.sec_tbl.set_rows(rows_sec)
        self.sec_tbl.set_tooltip_template(
            "{category} · 平均涨跌 {mean_chg:+.2f}% · 资金净流入 {flow:+.1f}亿元 · {count}只"
        )

        # 领涨 / 领跌 / 资金流（全市场数据，不受板块筛选影响；板块明细受筛选影响）
        source = pan if not pan.empty else pan_all
        if source.empty:
            return
        top = source.sort_values("chg_pct", ascending=False).head(8)
        bot = source.sort_values("chg_pct", ascending=True).head(8)
        fl = source.sort_values("fund_flow", ascending=False).head(8)
        rows_gain = [
            {"name": r["name"], "category": r["category"], "chg": float(r["chg_pct"])}
            for _, r in top.iterrows()
        ]
        self.gain_tbl.set_rows(rows_gain)
        self.gain_tbl.set_on_activate(self._on_rank_activated)
        self.gain_tbl.set_tooltip_template(
            "{name} · {category} · 涨跌幅 {chg:+.2f}%\n正值: 上涨 | 负值: 下跌"
        )
        rows_lag = [
            {"name": r["name"], "category": r["category"], "chg": float(r["chg_pct"])}
            for _, r in bot.iterrows()
        ]
        self.lag_tbl.set_rows(rows_lag)
        self.lag_tbl.set_on_activate(self._on_rank_activated)
        self.lag_tbl.set_tooltip_template(
            "{name} · {category} · 涨跌幅 {chg:+.2f}%\n正值: 上涨 | 负值: 下跌"
        )
        rows_flow = [
            {"name": r["name"], "category": r["category"], "fund": float(r["fund_flow"])}
            for _, r in fl.iterrows()
        ]
        self.flow_tbl.set_rows(rows_flow)
        self.flow_tbl.set_on_activate(self._on_rank_activated)
        self.flow_tbl.set_tooltip_template(
            "{name} · {category} · 净流入 {fund:+.1f}亿元\n正值: 资金净流入 | 负值: 资金净流出"
        )

        # 供需/库存信号表降级：资讯未加载时用持仓异动数据填充，避免空表
        if not self._sd_rows:
            self._fill_sd_fallback(pan_all)

    def _fill_sd_fallback(self, pan_all: pd.DataFrame) -> None:
        """供需/库存信号表降级填充：资讯未就绪时，基于持仓异动+涨跌幅生成替代信号。

        逻辑：增仓+上涨 → 偏紧利多；减仓+下跌 → 宽松利空；其余 → 平衡。
        strength 经 sigmoid 归一化至 [-1, 1]，与 _fill_news 的 bias 比例尺一致。
        参数:
            pan_all: compute_panorama 返回的全市场 DataFrame"""
        if pan_all.empty:
            self.sd_tbl.set_rows([])
            self._sd_hdr.setText("供需 / 库存信号（财经资讯 云端研判）")
            return
        # 按板块分组，取各板块内持仓变化均值作为强度代理
        rows = []
        for cat in sorted({r[2] for r in self.mdm.universe}):
            cat_df = pan_all[pan_all["category"] == cat]
            if cat_df.empty:
                continue
            avg_oi = float(cat_df["oi_chg"].mean())
            avg_chg = float(cat_df["chg_pct"].mean())
            # 综合强度：持仓变化 60% + 涨跌方向 40%，经 sigmoid 归一化至约 [-1, 1]
            raw = avg_oi * 0.6 + avg_chg * 0.4
            strength = raw / (1.0 + abs(raw))  # sigmoid-like 缩放，避免极端值
            if strength > 0.2:
                direction, verdict = "▲ 偏紧", "增仓利多"
                strength_txt = f"紧 {strength*100:+.0f}%"
            elif strength < -0.2:
                direction, verdict = "▼ 宽松", "减仓利空"
                strength_txt = f"宽 {abs(strength*100):+.0f}%"
            else:
                direction, verdict = "● 平衡", "供需平衡"
                strength_txt = "平衡"
            # 取该板块代表性品种作为参考案例
            sample_name = cat_df.iloc[0]["name"] if not cat_df.empty else "—"
            rows.append(
                {
                    "cat": cat,
                    "strength": round(strength, 3),
                    "strength_txt": strength_txt,
                    "signal": f"{direction} {verdict}",
                    "sample": sample_name,
                }
            )
        # 按强度绝对值排序
        rows.sort(key=lambda r: abs(r["strength"]), reverse=True)
        self.sd_tbl.set_rows(rows)
        self._sd_hdr.setText(
            f"供需 / 库存信号（{len(rows)} 个板块 · 持仓异动代理，资讯加载后将自动更新）"
        )
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self._sd_time.setText(f"数据更新时间: {ts}（代理模式）")

    # ---- 资讯 + 资讯解读 ----
    def _run_news(self):
        """运行news。"""
        if getattr(self, "_news_running", False):
            return
        self._news_running = True
        # M5-07②：记录抓取发起时间（showEvent 的 5min 自动刷新节流依据；
        # 失败也算 —— 避免网络异常时每次切页都重试轰炸 13 源）
        self._news_last_ts = time.time()
        self.news_btn.setEnabled(False)
        self.news_btn.setText("解读中…")
        self.news_stop_btn.setEnabled(True)
        self.news_prog.setVisible(True)
        self.news_prog.setValue(0)
        self.news_status.setText(
            "正在并发爬取 13 个财经资讯源（财联社/东方财富/和讯/同花顺/"
            "华尔街见闻/金十/新浪财经/金投网/中金在线/中证网/证券时报/凤凰财经/期货日报）…"
        )

        def work(worker):
            """处理work。"""
            from ..ai import news_feed as _nf

            news = _nf.fetch_all_news(
                limit=60,
                per_source_timeout=8,  # M4-09：单源超时 8s（避免个别源拖垮整体）
                on_progress=lambda d, t, txt: worker.emit_progress(int(d / t * 100), txt),
                should_abort=worker.isInterruptionRequested,
            )
            # 市场级 云端研判
            bias = _news_overall_bias(news)
            p_up = max(0.05, min(0.95, 0.5 + 0.5 * bias))
            exp = round(bias * 3.0, 2)
            risk_label = "高" if abs(bias) > 0.4 else ("中" if abs(bias) > 0.15 else "低")
            res = {
                "p_up": p_up,
                "expected_return_pct": exp,
                "risk": {"label": risk_label, "score": int(abs(bias) * 100)},
            }
            analysis = _nf.ai_analyze_news(news, res, "期货市场", "全市场", mdm=self.mdm)
            # 当前品种技术面研判（与资讯偏置联动）
            tech = self._compute_technical(self.cur_symbol, self.cur_period, news_bias=bias)
            # 各板块供需 / 库存信号
            sd_rows = []
            for c in sorted({r[2] for r in self.mdm.universe}):
                b = _nf.news_bias_for_symbol(c, c, c, news)
                sd_rows.append((c, b["bias"], b["matched"], b["samples"]))
            return news, analysis, sd_rows, tech

        def done(payload):
            """处理done。

            参数:
                payload"""
            news, analysis, sd_rows, tech = payload
            self._news = news
            self._fill_news(news, analysis, sd_rows, tech)
            # 资讯情绪分布 → 市场情绪状态灯
            bull = bear = neutral = 0
            for it in news.get("items", []):
                s = float(it.get("sentiment", 0))
                if s > 0.05:
                    bull += 1
                elif s < -0.05:
                    bear += 1
                else:
                    neutral += 1
            self._news_sent = (bull, bear, neutral)
            tot = bull + bear + neutral
            if tot:
                if bull >= bear:
                    lvl, val = "good", f"偏多 {bull}/{tot}"
                else:
                    lvl, val = "bad", f"偏空 {bear}/{tot}"
                tip = f"利好 {bull} · 利空 {bear} · 中性 {neutral}"
            else:
                lvl, val, tip = "neutral", "样本不足", ""
            self.tile_sent.set_status(lvl, val, tip)
            total = len(news.get("items", []))
            cov = news.get("source_coverage") or {}
            active = cov.get("active_sources", 0)
            tsrc = cov.get("total_sources", 0)
            conf = analysis.get("confidence")
            ts = dt.datetime.now().strftime("%H:%M:%S")
            conf_txt = f" · 综合置信度 {conf*100:.0f}%" if isinstance(conf, (int, float)) else ""
            self.news_status.setText(
                f"已更新 {ts} · 抓取 {total} 条 · 信源覆盖 {active}/{tsrc}{conf_txt} · 云端研判完成"
            )
            self.news_prog.setValue(100)
            self.news_prog.setVisible(False)
            self._restore_news_btn()

        def err(msg):
            """处理err。

            参数:
                msg"""
            self.news_status.setText(f"资讯获取失败：{msg}（将使用已有缓存或稍后重试）")
            self.news_prog.setVisible(False)
            self._restore_news_btn()

        self._run_worker(
            work,
            done,
            err,
            on_progress=self._on_news_progress,
            on_interrupted=self._on_news_interrupted,
        )

    def _restore_news_btn(self):
        """处理restorenewsbtn。"""
        self._news_running = False
        self.news_btn.setEnabled(True)
        self.news_btn.setText("KP资讯解读")
        if getattr(self, "news_stop_btn", None) is not None:
            self.news_stop_btn.setEnabled(False)
        if getattr(self, "news_prog", None) is not None:
            self.news_prog.setVisible(False)

    # ------------------------------------------------------------------
    # M4-09：资讯抓取 进度 + 取消
    # ------------------------------------------------------------------
    def _stop_news(self) -> None:
        """取消当前资讯抓取（M4-09）：已完成的源仍会展示。"""
        if not getattr(self, "_workers", None):
            self._restore_news_btn()
            return
        self._workers[-1].requestInterruption()
        self.news_stop_btn.setEnabled(False)
        self.news_status.setText("已请求取消资讯抓取，正在收尾已完成的源…")

    def _on_news_progress(self, pct: int, text: str) -> None:
        """资讯抓取进度回调（M4-09）：「已完成 x/13 源」。

        参数:
            pct: int — 0~100 真实百分比
            text: str — 引擎上报的「已完成 x/总源数 源」文本
        """
        if getattr(self, "_closed", False):
            return
        try:
            self.news_prog.setValue(pct)
            self.news_status.setText(f"正在并发抓取财经资讯…（{text}）")
        except Exception:  # noqa: BLE001
            pass

    def _on_news_interrupted(self) -> None:
        """资讯抓取被用户取消：恢复界面，已抓取结果（若有）保留展示。"""
        self.news_prog.setVisible(False)
        self.news_status.setText("资讯抓取已取消（已完成的源结果保留）。")
        self._restore_news_btn()

    def _on_rank_activated(self, row: dict) -> None:
        """领涨/领跌/资金流榜单点击回调：同步到 symbol/period 并刷新。

        参数:
            row: dict，含 name/category/chg 等字段"""
        name = row.get("name", "")
        for r in self.mdm.universe:
            if r[1] == name:
                idx = self.sym_cb.findData(symbol_code(r))
                if idx >= 0:
                    self.sym_cb.setCurrentIndex(idx)
                break

    def _fill_news(self, news, analysis, sd_rows, tech=None):
        """处理fillnews。

        参数:
            news
            analysis
            sd_rows
            tech"""
        self._sd_rows = sd_rows
        p = pal()

        # 精简研判摘要：由财经资讯直接推导「结果 / 趋势」，不再罗列新闻列表
        self._fill_summary(news, analysis, p)

        # 保存并渲染（综合研判 + 技术面解读）
        self._ai_analysis = analysis
        self._tech = tech
        self._render_ai(analysis, tech)

        # 供需 / 库存信号表（RankTable：排名列 + 信号强度比例条 + 点击排序）
        # 方向 + 研判 合并为单「信号」列（如「▲ 偏紧 · 去库利多」），降低列宽压力、提升可读性
        # strength: 净供需指数（>0.05 供需紧/库存不足，<-0.05 供应宽松/库存过剩）
        sd_out = []
        for c, bias, matched, samples in sd_rows:
            if bias > 0.05:
                direction, verdict = "▲ 偏紧", "去库利多"
                strength_txt = f"紧 {bias*100:+.0f}%"
            elif bias < -0.05:
                direction, verdict = "▼ 宽松", "累库利空"
                strength_txt = f"宽 {abs(bias*100):+.0f}%"
            else:
                direction, verdict = "● 平衡", "供需平衡"
                strength_txt = "平衡"
            sd_out.append(
                {
                    "cat": c,
                    "strength": float(bias),
                    "strength_txt": strength_txt,
                    "signal": f"{direction} {verdict}",
                    "sample": (samples[0] if samples else "—"),
                }
            )
        self.sd_tbl.set_rows(sd_out)
        self._sd_hdr.setText(f"供需 / 库存信号（{len(sd_out)} 个板块 · 财经资讯 云端研判）")

    # ------------------------------------------------------------------
    # 精简研判摘要：直接呈现「由财经资讯推导出的结果 / 趋势」
    # ------------------------------------------------------------------
    def _fill_summary(self, news: dict, analysis: dict, p: dict) -> None:
        """根据多源资讯与 AI 研判，生成一行精简摘要（方向 + 依据 + 关键事件）。

        参数:
            news: 抓取到的多源资讯
            analysis: ai_analyze_news 返回的研判结果
            p: 主题调色板"""
        items = news.get("items", [])
        total = len(items)
        cov = analysis.get("source_coverage") or news.get("source_coverage") or {}
        active = cov.get("active_sources", 0)
        tsrc = cov.get("total_sources", 0)
        conf = analysis.get("confidence")
        bias = float(analysis.get("weighted_bias") or 0.0)
        if bias > 0.05:
            direction, dcol = "偏多", p["up"]
        elif bias < -0.05:
            direction, dcol = "偏空", p["down"]
        else:
            direction, dcol = "中性", p["sub"]
        arrow = "▲" if bias > 0.05 else ("▼" if bias < -0.05 else "●")
        conf_txt = f" · 综合置信度 {conf*100:.0f}%" if isinstance(conf, (int, float)) else ""
        src_txt = (
            f"依据 <b>{total}</b> 条资讯 / <b>{active}/{tsrc}</b> 信源{conf_txt}，"
            f"资讯面整体<b style='color:{dcol}'>{direction} {arrow}</b>。"
        )

        # 一句话研判（brief 已由 LLM/规则合成，含方向与关键矛盾）
        brief = (analysis.get("brief") or "").strip()
        # 关键驱动事件（Top 3）—— 兼容 dict / str 两种元素格式
        kes = analysis.get("key_events") or []
        kes_html = ""
        if kes:
            li = []
            for k in kes[:3]:
                if isinstance(k, dict):
                    li.append(
                        f"<li style='margin:1px 0'>{self._escape(k.get('title', ''))}"
                        f"<span style='color:{p['sub']}'>（{self._escape(k.get('source', ''))}·"
                        f"{k.get('sentiment', '')}）</span></li>"
                    )
                else:
                    li.append(f"<li style='margin:1px 0'>{self._escape(k)}</li>")
            lis = "".join(li)
            kes_html = (
                f"<p style='margin:4px 0 0'><b style='color:{p['text']}'>"
                f"🔑 关键驱动事件</b></p>"
                f"<ul style='margin:2px 0;padding-left:18px;font-size:12.5px'>{lis}</ul>"
            )
        # 可操作洞察（兼容 LLM 返回字符串或列表两种形态）
        act_raw = analysis.get("actionable_insights") or ""
        if isinstance(act_raw, list):
            act = "；".join(str(x) for x in act_raw)
        else:
            act = str(act_raw).strip()
        act_html = (
            f"<p style='margin:4px 0 0'><b style='color:#f59e0b'>🎯 关注建议</b> {act}</p>"
            if act
            else ""
        )

        # QLabel 通过 setText 承载富文本（无 setHtml 方法）
        self.news_summary.setTextFormat(Qt.TextFormat.RichText)
        self.news_summary.setText(
            f"<div style='font-size:13px;line-height:1.6;color:{p['text']}'>"
            f"{src_txt}"
            + (f"<p style='margin:4px 0 0'>{brief}</p>" if brief else "")
            + kes_html
            + act_html
            + "</div>"
        )

    @staticmethod
    def _escape(text: str) -> str:
        """转义 HTML 特殊字符，避免资讯标题破坏摘要排版。"""
        return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _render_ai(self, a, tech=None):
        """渲染右侧 AI 双 Tab：综合研判 + 技术面解读。"""
        # ===== Tab1：AI 综合研判（市场趋势 + 多空对比 + 趋势预测 + 风险）=====
        tone = (a.get("trend") or "").strip()
        risk = (a.get("risk") or "").strip()
        sugg = (a.get("suggestion") or "").strip()
        kes = a.get("key_events") or []
        hot = a.get("hot_symbols") or {}
        act = a.get("actionable_insights") or ""
        model = a.get("model", "heuristic")
        p = pal()
        cov = a.get("source_coverage") or {}
        consensus = a.get("consensus") or {}
        conf = a.get("confidence")
        wbias = a.get("weighted_bias")
        parts = []
        parts.append(f"<h3 style='margin:2px 0 6px;color:{p['text']}'>模型：{model}</h3>")
        # 信源覆盖 / 跨源一致性 / 综合置信度 概览条
        active = cov.get("active_sources", 0)
        tsrc = cov.get("total_sources", 0)
        cov_line = (
            f"<b style='color:{p['text']}'>信源覆盖</b> {active}/{tsrc}"
            f"：{('、'.join(cov.get('active', [])) or '—')}"
        )
        if consensus.get("sources", 0) >= 2:
            con_line = (
                f" ｜ <b style='color:{p['text']}'>跨源一致性</b> "
                f"{consensus['direction']}（一致度 {consensus['agree']*100:.0f}%，"
                f"看多 {consensus['bull']}/看空 {consensus['bear']} 源）"
            )
        else:
            con_line = f" ｜ <b style='color:{p['text']}'>跨源一致性</b> 样本不足"
        conf_line = (
            f" ｜ <b style='color:{p['text']}'>综合置信度</b> " f"{conf*100:.0f}%"
            if isinstance(conf, (int, float))
            else ""
        )
        wb_line = (
            f" ｜ <b style='color:{p['text']}'>加权偏置</b> {wbias:+.2f}"
            if isinstance(wbias, (int, float))
            else ""
        )
        banner = (
            f"<div style='background:{p['card']};border:1px solid {p['border']};"
            f"border-radius:8px;padding:6px 10px;margin:4px 0;font-size:12px;color:{p['sub']}'>"
            f"{cov_line}{con_line}{conf_line}{wb_line}</div>"
        )
        parts.append(banner)
        # 一句话情报摘要（高亮，直击方向与关键矛盾）
        brief = (a.get("brief") or "").strip()
        if brief:
            parts.append(
                f"<div style='background:linear-gradient(90deg, {p['accent']}22, {p['card']});"
                f"border-left:4px solid {p['accent']};border-radius:8px;padding:8px 12px;"
                f"margin:6px 0;font-size:13px;line-height:1.55;color:{p['text']}'>"
                f"<b style='color:{p['accent']}'>📌 情报摘要</b><br>{brief}</div>"
            )
        # 核心驱动因素（兼容 LLM 返回字符串 / 列表两种形态）
        drivers = a.get("drivers") or []
        if not isinstance(drivers, list):
            drivers = [drivers]
        if drivers:
            d_html = "".join(f"<li style='margin:1px 0'>{self._escape(d)}</li>" for d in drivers)
            parts.append(
                f"<p style='margin:6px 0'><b style='color:#8b5cf6'>🧩 核心驱动因素</b></p>"
                f"<ul style='margin:2px 0;padding-left:18px;font-size:12.5px;line-height:1.5'>"
                f"{d_html}</ul>"
            )
        # 板块轮动读数（强势 / 弱势板块）
        srot = []

        if srot:
            hot_sectors = [s for s in srot if s.get("score", 0) > 0.05][:3]
            cold_sectors = [s for s in srot if s.get("score", 0) < -0.05][:3]
            hot_html = (
                " ".join(
                    f"<span style='background:{p['up']};color:{p['text']};border-radius:6px;"
                    f"padding:1px 7px;margin:1px;display:inline-block'>"
                    f"▼ {s['sector']} {s['score']:+.2f}</span>"
                    for s in hot_sectors
                )
                or f"<span style='color:{p['sub']}'>暂无</span>"
            )
            cold_html = (
                " ".join(
                    f"<span style='background:{p['down']};color:{p['text']};border-radius:6px;"
                    f"padding:1px 7px;margin:1px;display:inline-block'>▼"
                    f" {s['sector']} {s['score']:+.2f}</span>"
                    for s in cold_sectors
                )
                or f"<span style='color:{p['sub']}'>暂无</span>"
            )
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['text']}'>🔥 板块轮动</b><br>"
                f"<span style='font-size:12px;color:{p['sub']}'>强势：</span>{hot_html} "
                f"<span style='font-size:12px;color:{p['sub']}'>｜ 弱势：</span>{cold_html}</p>"
            )
        # 多空力量对比（技术 + 资讯综合）
        parts.append(self._bullbear_html(tech, consensus, wbias))
        # 全局市场认知框架（多空结构 / 板块轮动 / 资金 / 资讯情绪 / 情景概率）
        parts.append(self._global_framework_html())
        if tone:
            parts.append(
                f"<p style='margin:6px 0'><b style='color:#3b82f6'>📈 市场趋势研判</b><br>{tone}</p>"
            )
        # 情景分析（乐观 / 中性 / 悲观三档概率）
        sc = a.get("scenarios") or {}
        if sc:
            parts.append(self._scenarios_html(sc, p))
        # 趋势预测与综合研判依据（融合技术面 + 资讯面）
        parts.append(self._outlook_html(a, tech))
        if risk:
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['up']}'>⚠️ 风险提示</b><br>{risk}</p>"
            )
        if sugg:
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['down']}'>💡 关注建议</b><br>{sugg}</p>"
            )
        if kes:
            li = []
            for k in kes[:6]:
                if isinstance(k, dict):
                    li.append(
                        f"<li style='margin:1px 0'>{self._escape(k.get('title', ''))}"
                        f"<span style='color:{p['sub']}'>（{self._escape(k.get('source', ''))}·"
                        f"{k.get('sentiment', '')}）</span></li>"
                    )
                else:
                    li.append(f"<li style='margin:1px 0'>{self._escape(k)}</li>")
            items = "".join(li)
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['text']}'>🔑 关键事件</b></p>"
                f"<ul style='margin:2px 0;padding-left:18px'>{items}</ul>"
            )
        # 关注品种与逻辑（兼容 LLM 返回字符串 / 列表两种形态）
        wl = a.get("watchlist") or []
        if not isinstance(wl, list):
            wl = [wl]
        if wl:
            wl_html = " ".join(
                f"<span style='background:{p['card']};border:1px solid {p['border']};"
                f"border-radius:6px;padding:2px 8px;margin:1px;display:inline-block;"
                f"font-size:12px;color:{p['text']}'>👁 {self._escape(w)}</span>"
                for w in wl
            )
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['text']}'>👁 关注品种</b><br>{wl_html}</p>"
            )
        if hot:
            top = sorted(hot.items(), key=lambda x: -x[1])[:8]
            chips = " ".join(
                f"<span style='background:{p['card']};border:1px solid {p['border']};"
                f"border-radius:6px;padding:1px 6px;margin:1px;display:inline-block'>{k}×{v}</span>"
                for k, v in top
            )
            parts.append(
                f"<p style='margin:6px 0'><b style='color:{p['text']}'>🔥 活跃品种</b><br>{chips}</p>"
            )
        if act:
            parts.append(
                f"<p style='margin:6px 0'><b style='color:#f59e0b'>🎯 可操作洞察</b><br>{act}</p>"
            )
        self.ai_view.setHtml(
            "<div style='font-size:13px;line-height:1.6'>" + "".join(parts) + "</div>"
        )

        # ===== Tab2：技术面解读（当前品种）=====
        self.tech_view.setHtml(self._render_tech(tech))

    # ------------------------------------------------------------------
    # 全局市场认知框架（融合全景市场结构 + 资讯情绪，形成系统认知）
    # ------------------------------------------------------------------
    def _global_framework_html(self):
        """处理globalframeworkhtml。"""
        p = pal()
        ctx = self._market_ctx
        if not ctx:
            return ""
        bull, bear, neutral = self._news_sent
        ntot = bull + bear + neutral
        breadth = float(ctx.get("breadth", 0.0))
        net = float(ctx.get("net_flow", 0.0))
        avg = float(ctx.get("avg", 0.0))
        lead = ctx.get("lead", "—")
        lag = ctx.get("lag", "—")
        posture = (
            "多头主导"
            if breadth >= 0.55
            else (
                "偏多震荡"
                if breadth >= 0.45
                else "多空均衡" if breadth >= 0.4 else "偏空震荡" if breadth >= 0.25 else "空头主导"
            )
        )
        fund_txt = f"{'净流入' if net >= 0 else '净流出'}{abs(net):.1f}亿"
        if ntot:
            news_dir = (
                f"资讯偏多（利好 {bull}/利空 {bear}）"
                if bull >= bear
                else f"资讯偏空（利空 {bear}/利好 {bull}）"
            )
            news_align = (breadth >= 0.5 and bull >= bear) or (breadth < 0.5 and bear > bull)
        else:
            news_dir = "资讯样本不足"
            # 修复 UnboundLocalError（L2238 访问 news_align）：资讯样本不足
            # 时无法印证资金面，视为「无印证」→ 显示"出现背离，需警惕"（保守）。
            news_align = False
        up_score = breadth * 0.6 + ((bull / ntot) if ntot else 0.5) * 0.4
        p_up = max(0.05, min(0.95, up_score))
        p_down = 1 - p_up
        align_txt = "相互印证" if news_align else "出现背离，需警惕"
        return f"""
        <p style='margin:6px 0 2px'><b style='color:#8b5cf6'>🧭 全局市场认知框架</b></p>
        <ul style='margin:2px 0 6px;padding-left:18px;font-size:12.5px;line-height:1.5'>
          <li><b>多空结构</b>：全市场上涨占比 <b>{breadth*100:.0f}%</b>，呈「{posture}」；平均涨跌 {avg:+.2f}%。</li>
          <li><b>板块轮动</b>：领涨 <span style='color:{p['up']}'>{lead}</span> ／ 领跌 \
<span style='color:{p['down']}'>{lag}</span>，资金在强弱板块间切换。</li>
          <li><b>资金态度</b>：全市场资金{fund_txt}，{'增量资金入场支撑价格' if net >= 0 else '资金撤离压制价格'}。</li>
          <li><b>资讯情绪</b>：{news_dir}，与价格结构{align_txt}。</li>
          <li><b>情景概率（综合）</b>：偏多情景 ≈ <b>{p_up*100:.0f}%</b> ｜ 偏空情景 ≈ <b>{p_down*100:.0f}%</b>。</li>
        </ul>
        """

    # ------------------------------------------------------------------
    # 多空力量对比（技术面 + 资讯面综合评分，可视化条形）
    # ------------------------------------------------------------------
    def _bullbear_html(self, tech, consensus, wbias):
        """处理bullbearhtml。

        参数:
            tech
            consensus
            wbias"""
        p = pal()
        if not tech:
            # 无技术数据时退化为仅资讯偏置
            nb = wbias if isinstance(wbias, (int, float)) else 0.0
            force = max(-100.0, min(100.0, nb * 100))
        else:
            force = tech.get("force", 0.0)
        bull_pct = max(0.0, min(100.0, (force + 100) / 2))
        bear_pct = 100.0 - bull_pct
        col = pal()["up"] if force > 15 else pal()["down"] if force < -15 else "#f59e0b"
        verdict = (
            "多头占优"
            if force > 35
            else (
                "偏多"
                if force > 15
                else "空头占优" if force < -35 else "偏空" if force < -15 else "多空均衡"
            )
        )
        nb = wbias if isinstance(wbias, (int, float)) else 0.0
        nb_txt = "偏多" if nb > 0.05 else "偏空" if nb < -0.05 else "中性"
        # 资讯多空源
        bull_src = consensus.get("bull", 0)
        bear_src = consensus.get("bear", 0)
        return (
            f"<div style='margin:6px 0;'>"
            f"<b style='color:{p['text']}'>⚖️ 多空力量对比</b> "
            f"<span style='color:{col};font-weight:bold'>{verdict}</span>"
            f"<span style='color:{p['sub']};font-size:12px'>（资讯偏置 {nb_txt} "
            f"· 看多 {bull_src}/看空 {bear_src} 源）</span><br>"
            f"<div style='position:relative;height:16px;border-radius:8px;overflow:hidden;"
            f"background:{pal()['down']};margin-top:3px;'>"
            f"<div style='position:absolute;left:0;top:0;bottom:0;width:{bull_pct:.0f}%;"
            f"background:{pal()['up']};'></div>"
            f"<div style='position:absolute;width:100%;text-align:center;line-height:16px;"
            f"color:{p['text']};font-size:11px;'>多头 {bull_pct:.0f}% ｜ 空头 {bear_pct:.0f}%</div>"
            f"</div></div>"
        )

    # ------------------------------------------------------------------
    # 趋势预测与综合研判依据（融合技术面形态 + 资讯面）
    # ------------------------------------------------------------------
    def _outlook_html(self, a, tech):
        """处理outlookhtml。

        参数:
            a
            tech"""
        p = pal()
        # 提取 AI 综合研判给出的方向词
        tone = a.get("trend") or ""
        if "偏多" in tone or "看多" in tone or "利多" in tone:
            news_dir = "偏多"
        elif "偏空" in tone or "看空" in tone or "利空" in tone:
            news_dir = "偏空"
        else:
            news_dir = "中性"
        tech_dir = "—"
        if tech:
            f = tech.get("force", 0.0)
            tech_dir = "偏多" if f > 15 else "偏空" if f < -15 else "中性"
        if tech_dir == news_dir or tech_dir == "—":
            synth = "技术面与资讯面方向一致，信号共振，研判可靠性较高"
        elif news_dir == "—":
            synth = "资讯面暂无明确倾向，以技术面形态为主要参考"
        else:
            synth = "技术面与资讯面出现分歧，建议等待方向确认、控制仓位"
        # 风险提示补充
        risk_note = ""
        if tech:
            if tech.get("kdj_over"):
                risk_note += "KDJ 已进入超买区，警惕短线回踩；"
            if tech.get("kdj_under"):
                risk_note += "KDJ 已进入超卖区，存在技术反弹需求；"
            if tech.get("rsi_over"):
                risk_note += "RSI 偏高，上行动能或衰减；"
            if tech.get("band_expand"):
                risk_note += "布林带开口向上扩张，趋势或加速但波动加大；"
            if tech.get("golden"):
                risk_note += "MACD 刚金叉，短多信号初现；"
            if tech.get("death"):
                risk_note += "MACD 刚死叉，短空信号初现；"
        return (
            f"<p style='margin:6px 0'><b style='color:#8b5cf6'>🔮 趋势预测与综合研判</b><br>"
            f"结合最新财经资讯（{news_dir}）、技术形态（均线/MACD/布林，{tech_dir}）与图表结构，"
            f"{synth}。"
            + (
                f"<br><span style='color:{p['sub']};font-size:12px'>形态补充：{risk_note}</span>"
                if risk_note
                else ""
            )
            + "</p>"
        )

    # ------------------------------------------------------------------
    # 情景分析（乐观 / 中性 / 悲观三档概率条）
    # ------------------------------------------------------------------
    def _scenarios_html(self, sc: dict, p: dict) -> str:
        """渲染情景分析（乐观 / 中性 / 悲观三档概率条）。

        兼容 LLM 返回字典 {optimistic, base, pessimistic} 或列表（按顺序映射）两种形态。

            参数:
                sc: 三档情景（dict 或 list）
                p: 主题调色板"""
        if isinstance(sc, list):
            # 模型可能返回三档列表，按顺序映射到 乐观/中性/悲观
            labels = ["乐观", "中性", "悲观"]
            cols = [p["up"], "#f59e0b", p["down"]]
            rows = []
            for i in range(3):
                item = sc[i] if i < len(sc) and isinstance(sc[i], dict) else {}
                rows.append((labels[i], item, cols[i]))
        elif isinstance(sc, dict):
            rows = [
                ("乐观", sc.get("optimistic", {}) or {}, p["up"]),
                ("中性", sc.get("base", {}) or {}, "#f59e0b"),
                ("悲观", sc.get("pessimistic", {}) or {}, p["down"]),
            ]
        else:
            return ""
        blocks = []
        for label, item, col in rows:
            if not isinstance(item, dict):
                item = {}
            prob = float(item.get("p", 0.0) or 0.0)
            desc = self._escape(item.get("desc", ""))
            pct = max(0.0, min(100.0, prob * 100))
            blocks.append(
                f"<div style='margin:4px 0'>"
                f"<div style='display:flex;justify-content:space-between;font-size:12px;"
                f"color:{p['text']}'><span>{label}</span><b>{pct:.0f}%</b></div>"
                f"<div style='position:relative;height:10px;border-radius:5px;overflow:hidden;"
                f"background:{p['card']};margin-top:2px'>"
                f"<div style='position:absolute;left:0;top:0;bottom:0;width:{pct:.0f}%;"
                f"background:{col};'></div></div>"
                f"<div style='font-size:11px;color:{p['sub']};margin-top:1px'>{desc}</div>"
                f"</div>"
            )
        return (
            f"<p style='margin:6px 0'><b style='color:#10b981'>🎲 情景分析</b></p>"
            f"<div style='font-size:12.5px;line-height:1.4'>{''.join(blocks)}</div>"
        )

    # ------------------------------------------------------------------
    # 技术面研判计算（当前品种：均线 / MACD / 布林 / KDJ / RSI / OBV / 支撑阻力 / 多空力）
    # ------------------------------------------------------------------
    def _compute_technical(self, symbol, period, news_bias=0.0):
        """计算technical。

        参数:
            symbol
            period
            news_bias"""
        try:
            df = self.mdm.get_bars(symbol, period, 260)
            if df is None or len(df) < 30:
                return None
            ind = add_indicators(df)
            ma = {k: float(ind[f"MA{k}"].iloc[-1]) for k in (5, 10, 20, 60)}
            last = float(ind["close"].iloc[-1])
            bull_align = ma[5] >= ma[10] >= ma[20] >= ma[60]
            bear_align = ma[5] <= ma[10] <= ma[20] <= ma[60]
            # MACD
            dif = float(ind["DIF"].iloc[-1])
            dea = float(ind["DEA"].iloc[-1])
            hist = float(ind["MACD"].iloc[-1])
            dif0 = float(ind["DIF"].iloc[-2])
            dea0 = float(ind["DEA"].iloc[-2])
            golden = dif0 <= dea0 and dif > dea
            death = dif0 >= dea0 and dif < dea
            macd_bull = dif > dea
            # 布林带
            bup = float(ind["BOLL_UP"].iloc[-1])
            bmid = float(ind["BOLL_MID"].iloc[-1])
            blow = float(ind["BOLL_LOW"].iloc[-1])
            band_w = (bup - blow) / bmid * 100 if bmid else 0.0
            bup0 = float(ind["BOLL_UP"].iloc[-2])
            blow0 = float(ind["BOLL_LOW"].iloc[-2])
            band_expand = (bup - blow) > (bup0 - blow0)
            pct_b = (last - blow) / (bup - blow) if (bup - blow) else 0.5
            above_mid = last > bmid
            # KDJ / RSI
            k = float(ind["K"].iloc[-1])
            d = float(ind["D"].iloc[-1])
            j = float(ind["J"].iloc[-1])
            kdj_over = k > 80 and d > 80
            kdj_under = k < 20 and d < 20
            rsi6 = float(ind["RSI6"].iloc[-1])
            rsi14 = float(ind["RSI14"].iloc[-1])
            rsi_over = rsi14 > 70
            rsi_under = rsi14 < 30
            # OBV 斜率
            obv = ind["OBV"].astype(float)
            obv_slope = float(obv.iloc[-1] - obv.iloc[-10])
            obv_bull = obv_slope > 0
            # 量能诊断（量比 + 量价背离）
            vol = ind["volume"].astype(float)
            vol_ma = float(vol.iloc[-20:].mean()) if len(vol) >= 20 else float(vol.mean())
            vol_recent = float(vol.iloc[-5:].mean())
            vol_ratio = (vol_recent / vol_ma) if vol_ma else 1.0
            price_up = last >= float(ind["close"].iloc[-2])
            # 价涨而 OBV 走平/下行，或价跌而 OBV 上行 → 量价背离
            vol_divergence = (price_up and not obv_bull) or ((not price_up) and obv_bull)
            # 支撑 / 阻力（近 40 根极值 + 布林带 + 均线）
            win = ind.iloc[-40:]
            res_recent = float(win["high"].max())
            sup_recent = float(win["low"].min())
            supports = []
            resist = []
            if sup_recent < last:
                supports.append(sup_recent)
            if blow < last:
                supports.append(blow)
            supports += [ma[60], ma[20]]
            if res_recent > last:
                resist.append(res_recent)
            if bup > last:
                resist.append(bup)
            supports = sorted({round(x, 2) for x in supports if x > 0})
            resist = sorted({round(x, 2) for x in resist if x > 0})
            # 多空力量技术评分
            score = 0.0
            score += 28 if bull_align else (-28 if bear_align else 0)
            score += 22 if macd_bull else -22
            score += 15 if obv_bull else -15
            score += 8 if rsi14 > 55 else -8 if rsi14 < 45 else 0
            score += 7 if above_mid else -7
            score = max(-100.0, min(100.0, score))
            force = max(-100.0, min(100.0, 0.62 * score + 0.38 * news_bias * 100))
            # 趋势强度标签（依赖 force，须在 force 定义之后计算）
            if force > 35:
                strength_label = "强多"
            elif force > 15:
                strength_label = "震荡偏多"
            elif force < -35:
                strength_label = "强空"
            elif force < -15:
                strength_label = "震荡偏空"
            else:
                strength_label = "中性震荡"
            # 交易计划（依 force 与支撑/阻力推导具体入场/止损/目标）
            stop_long = supports[0] if supports else round(last * 0.98, 2)
            entry_long = round((last + supports[0]) / 2, 2) if supports else last
            target_long = resist[0] if resist else round(last * 1.02, 2)
            entry_short = round((last + resist[0]) / 2, 2) if resist else last
            stop_short = resist[0] if resist else round(last * 1.02, 2)
            trade_plan = {
                "direction": "多" if force > 0 else ("空" if force < 0 else "观望"),
                "entry_long": entry_long,
                "stop_long": stop_long,
                "target_long": target_long,
                "entry_short": entry_short,
                "stop_short": stop_short,
            }
            return {
                "last": last,
                "ma": ma,
                "bull_align": bull_align,
                "bear_align": bear_align,
                "dif": dif,
                "dea": dea,
                "hist": hist,
                "golden": golden,
                "death": death,
                "macd_bull": macd_bull,
                "bup": bup,
                "bmid": bmid,
                "blow": blow,
                "band_w": band_w,
                "band_expand": band_expand,
                "pct_b": pct_b,
                "above_mid": above_mid,
                "k": k,
                "d": d,
                "j": j,
                "kdj_over": kdj_over,
                "kdj_under": kdj_under,
                "rsi6": rsi6,
                "rsi14": rsi14,
                "rsi_over": rsi_over,
                "rsi_under": rsi_under,
                "obv_bull": obv_bull,
                "obv_slope": obv_slope,
                "vol_ratio": vol_ratio,
                "vol_divergence": vol_divergence,
                "strength_label": strength_label,
                "supports": supports,
                "resist": resist,
                "score": score,
                "force": force,
                "news_bias": news_bias,
                "trade_plan": trade_plan,
            }
        except Exception:
            return None

    # ------------------------------------------------------------------
    # 技术面解读 HTML（逐指标解读 + 支撑阻力）
    # ------------------------------------------------------------------
    def _render_tech(self, tech):
        """渲染tech。

        参数:
            tech"""
        p = pal()
        if not tech:
            return (
                f"<div style='font-size:13px;color:{p['sub']};line-height:1.5'>"
                "当前品种数据不足（至少需要 30 根 K 线），暂无法生成技术面解读。"
                "请切换至其他合约或更长周期后重试。</div>"
            )
        name = self.cur_symbol
        for r in self.mdm.universe:
            if symbol_code(r) == self.cur_symbol:
                name = r[1]
                break
        last = tech["last"]
        ma = tech["ma"]
        # 均线系统
        align_txt = (
            "多头排列（MA5>MA10>MA20>MA60），均线向上发散，趋势偏强"
            if tech["bull_align"]
            else (
                "空头排列（MA5<MA10<MA20<MA60），均线向下发散，趋势偏弱"
                if tech["bear_align"]
                else "均线纠缠，方向待选择"
            )
        )
        ma_lines = (
            f"<li>当前价 <b>{last:,.2f}</b> 位于 "
            f"MA5 <b>{ma[5]:,.2f}</b>（{(last-ma[5])/ma[5]*100:+.2f}%）、"
            f"MA10 <b>{ma[10]:,.2f}</b>、MA20 <b>{ma[20]:,.2f}</b>、"
            f"MA60 <b>{ma[60]:,.2f}</b> 之间。</li>"
            f"<li>均线结构：<b>{align_txt}</b>。</li>"
        )
        # MACD
        macd_state = (
            "金叉初现（DIF 上穿 DEA），短多信号"
            if tech["golden"]
            else (
                "死叉初现（DIF 下穿 DEA），短空信号"
                if tech["death"]
                else (
                    "DIF 在 DEA 上方，多头动能占优"
                    if tech["macd_bull"]
                    else "DIF 在 DEA 下方，空头动能占优"
                )
            )
        )
        macd_lines = (
            f"<li>DIF <b>{tech['dif']:+.2f}</b>，DEA <b>{tech['dea']:+.2f}</b>，"
            f"柱状体 <b>{tech['hist']:+.2f}</b>。</li>"
            f"<li>状态：<b>{macd_state}</b>。</li>"
        )
        # 布林带
        boll_pos = (
            "价格运行于布林上轨附近，短期偏强但谨防回落"
            if tech["pct_b"] > 0.8
            else (
                "价格运行于布林下轨附近，短期偏弱但存在反弹"
                if tech["pct_b"] < 0.2
                else "价格在中轨附近震荡，方向不明" if tech["above_mid"] else "价格跌破中轨，偏弱"
            )
        )
        boll_lines = (
            f"<li>上轨 <b>{tech['bup']:,.2f}</b> / 中轨 <b>{tech['bmid']:,.2f}</b> / "
            f"下轨 <b>{tech['blow']:,.2f}</b>，带宽 <b>{tech['band_w']:.2f}%</b>"
            f"（{'扩张' if tech['band_expand'] else '收窄'}）。</li>"
            f"<li>位置：<b>{boll_pos}</b>（%B={tech['pct_b']*100:.0f}%）。</li>"
        )
        # KDJ / RSI
        kdj_state = (
            "超买（K/D>80），短线回踩风险"
            if tech["kdj_over"]
            else "超卖（K/D<20），反弹需求" if tech["kdj_under"] else "中性区间"
        )
        kdj_lines = (
            f"<li>K <b>{tech['k']:.1f}</b> / D <b>{tech['d']:.1f}</b> / J <b>{tech['j']:.1f}</b>"
            f"（{kdj_state}）。</li>"
            f"<li>RSI6 <b>{tech['rsi6']:.1f}</b> / RSI14 <b>{tech['rsi14']:.1f}</b>"
            f"（{'超买' if tech['rsi_over'] else '超卖' if tech['rsi_under'] else '中性'}）。</li>"
        )
        # OBV 量能 + 量能诊断
        vol_ratio = float(tech.get("vol_ratio", 1.0))
        vol_div = bool(tech.get("vol_divergence", False))
        obv_lines = (
            f"<li>OBV 近 10 根 {'走高' if tech['obv_bull'] else '走低'}，"
            f"量能{'配合价格上涨（量价齐升）' if tech['obv_bull'] else '配合价格下跌（量价齐跌）'}"
            f"，斜率 {tech['obv_slope']:+.0f}。</li>"
            f"<li>近 5 根均量 / 20 根均量 = <b>{vol_ratio:.2f}</b>"
            f"（{'放量' if vol_ratio > 1.2 else '缩量' if vol_ratio < 0.8 else '温和'}）。</li>"
        )
        if vol_div:
            obv_lines += (
                "<li style='color:#f59e0b'><b>⚠ 量价背离</b>："
                "价格与 OBV 方向不一致，当前趋势持续性存疑，警惕反转。</li>"
            )
        # 支撑阻力
        sup_txt = "、".join(f"{x:,.2f}" for x in tech["supports"][:4]) or "—"
        res_txt = "、".join(f"{x:,.2f}" for x in tech["resist"][:4]) or "—"
        sr_lines = (
            f"<li><span style='color:{p['up']}'>支撑位</span>：{sup_txt}</li>"
            f"<li><span style='color:{p['down']}'>阻力位</span>：{res_txt}</li>"
        )
        # 交易计划（依 force 与支撑/阻力推导）
        tp = tech.get("trade_plan", {}) or {}
        fv = tech["force"]
        strength = tech.get("strength_label") or (
            "强多"
            if fv > 35
            else (
                "震荡偏多"
                if fv > 15
                else "强空" if fv < -35 else "震荡偏空" if fv < -15 else "中性震荡"
            )
        )
        if fv > 0:
            plan_lines = (
                f"<li>倾向<b style='color:{p['up']}'>低吸 / 逢回调做多</b>："
                f"回踩支撑 <b>{tp.get('entry_long')}</b> 附近分批介入，"
                f"止损 <b>{tp.get('stop_long')}</b>（跌破支撑），"
                f"目标 <b>{tp.get('target_long')}</b>（上方阻力）。</li>"
            )
        elif fv < 0:
            plan_lines = (
                f"<li>倾向<b style='color:{p['down']}'>高抛 / 逢高做空</b>："
                f"反弹至 <b>{tp.get('entry_short')}</b> 附近承压则空，"
                f"止损 <b>{tp.get('stop_short')}</b>（突破阻力），"
                f"目标 <b>{tp.get('stop_long')}</b>（下方支撑）。</li>"
            )
        else:
            plan_lines = (
                "<li>方向不明，建议<b>区间波段、轻仓观望</b>，"
            )
        plan_lines += (
            f"<li>技术综合力 <b>{fv:+.0f}</b>、资讯偏置 <b>{tech.get('news_bias', 0):+.2f}</b>："
            f"若与右侧 AI 综合研判<b>一致</b>则信号共振、可信度提升；"
            f"若<b>背离</b>则降低仓位、等待确认。</li>"
        )
        return f"""
        <div style='font-size:13px;line-height:1.6;'>
            <h3 style='margin:2px 0 6px;color:{p['text']}'>📐 {name}（{self.cur_symbol} \
· {self.cur_period}）技术面解读</h3>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>一、均线系统（趋势方向）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{ma_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>二、MACD（动能与拐点）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{macd_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>三、布林带（波动与轨道）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{boll_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>四、KDJ / RSI（摆动超买超卖）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{kdj_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>五、量能与 OBV（资金态度）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{obv_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#3b82f6'>六、支撑位 / 阻力位（关键价位）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{sr_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#8b5cf6'>七、趋势强度与综合结论</b></p>
            <p style='margin:2px 0'>趋势强度判定为 <b>{strength}</b>；
            技术多空力评分 <b>{tech['score']:+.0f}</b>（±100），
            结合资讯偏置后综合力 <b>{tech['force']:+.0f}</b>。
            与右侧 AI 综合研判方向一致时信号共振、可信度提升；背离时降低仓位、等待确认。</p>

            <p style='margin:6px 0 2px'><b style='color:#8b5cf6'>八、交易计划（入场 / 止损 / 目标）</b></p>
            <ul style='margin:2px 0 6px;padding-left:18px'>{plan_lines}</ul>

            <p style='margin:6px 0 2px'><b style='color:#8b5cf6'>九、关键触发条件</b></p>
            <p style='margin:2px 0'>价格<b>有效突破</b>阻力 <span style='color:{p['down']}'>{res_txt}</span>
            则打开上行空间（可顺势跟随）；<b>有效跌破</b>支撑 <span style='color:{p['up']}'>{sup_txt}</span>
            则趋势转弱（需减仓 / 严格止损）。</p>
        </div>
        """

    # ------------------------------------------------------------------
    # 仅重算技术面（切换合约 / 周期时调用，避免重复抓取资讯）
    # ------------------------------------------------------------------
    def _refresh_tech(self):
        """刷新tech。"""
        if self._ai_analysis is None:
            return
        nb = _news_overall_bias(self._news) if self._news else 0.0
        tech = self._compute_technical(self.cur_symbol, self.cur_period, news_bias=nb)
        self._tech = tech
        self._render_ai(self._ai_analysis, tech)

    # ---- 工具 ----
    def _set(self, table, r, c, text, color=None):
        """设置相关对象。

        参数:
            table
            r
            c
            text
            color"""
        it = QTableWidgetItem(str(text))
        fg = (
            (QColor(color) if isinstance(color, str) else color)
            if color is not None
            else QColor(pal()["text"])
        )
        it.setForeground(fg)
        table.setItem(r, c, it)
        return it

    def _on_pick(self, row: int):
        """双击速览表某行 → 切换当前品种到该合约。

        参数:
            row: 被双击的行号（DataGrid.set_row_action 回调签名）。
        """
        it = self.watch.item(row, 0)
        if it is None:
            return
        name = it.text()
        code = None
        for r in self.mdm.universe:
            if r[1] == name:
                code = symbol_code(r)
                idx = self.sym_cb.findData(code)
                if idx >= 0:
                    self.sym_cb.setCurrentIndex(idx)
                break
        # 阶段 3：双击品种行直接带入预测页（少两次手动选择），由主窗口统一跳转
        if code:
            # 第 8 期修正：页面 key 必须与 main_window.NAV 一致（原 "predict" 会跳转失败）
            self.navigate_requested.emit("predict_ops", {"symbol": code, "period": self.cur_period})

    def set_theme(self, t: str) -> None:
        """设置主题。

        参数:
            t: str"""
        super().set_theme(t)
        self._style_cards()
        self._style_static()
        for tl in self.status_tiles:
            tl.set_theme(t)
        # 用新主题色重渲染资讯列表与 云端研判（含四状态灯已随 tiles 更新）
        if self._news is not None:
            self._fill_news(self._news, self._ai_analysis, self._sd_rows, self._tech)

    def _on_period_changed(self, index):
        """周期下拉框切换：同步更新主周期并刷新全景数据。"""
        periods = ["D", "W", "M"]
        if index < 0 or index >= len(periods):
            return
        new_period = periods[index]
        # 同步主周期选择器（月线 M 对应主周期中的月线选项）
        for i, p in enumerate(["1m", "5m", "15m", "30m", "1h", "4h", "D", "W", "M"]):
            if p == new_period:
                self.per_cb.setCurrentIndex(i)
                break
        self.cur_period = new_period
        # 阶段 3：与主周期切换走同一套异步全景刷新
        self._refresh_all_async()
