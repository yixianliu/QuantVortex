"""M1.2 设计系统（Design Tokens）：统一主色板 + 主题切换「一键全量刷新」。

背景（UPGRADE_PLAN M1.2）：
- 既有的 ``widgets.PALETTE`` 使用较暗的 ``#0f1116`` 背景与 ``#ef4444/#22c55e``
  涨跌色；专业设计规范要求统一为：主背景 ``#1e1e2e``、文本 ``#dcdcdc``、
  上涨 ``#ff4757``、下跌 ``#2ed573``。
- 本模块作为「单一事实来源」（single source of truth）：
  - ``DESIGN`` 定义上述规范色板（dark + light 双主题）；
  - ``apply_design()`` 把 ``DESIGN`` 注入 ``widgets.PALETTE``，并刷新所有已挂
    页面 / 图表 / 自绘控件的主题（一次调用完成全量刷新，消除页面级 inline
    setStyleSheet 不随主题切换刷新的历史缺陷）；
  - 颜�色常量对外只读暴露（``BG`` / ``TEXT`` / ``UP`` / ``DOWN`` / ``ACCENT``），
    供 QSS 生成、自绘控件、报告导出等复用，避免硬编码散落。

非破坏式：
- 既可直接 ``from .design_system import DESIGN, apply_design``；
- 也可通过 ``DESIGN_OVERRIDE`` 关闭覆盖（恢复 widgets 原 PALETTE），便于回归。
"""

from __future__ import annotations

from typing import Dict, Optional

__all__ = [
    "DESIGN",
    "BG",
    "TEXT",
    "UP",
    "DOWN",
    "ACCENT",
    "SUB",
    "BORDER",
    "CARD",
    "apply_design",
    "reset_design",
    "design_tokens",
    "token",
    "status_color",
    "status_qss",
    "font_size",
    "space",
    "radius",
    "build_qss",
    "build_table_qss",
    "_QSS_TEMPLATE",
]

# 语义状态色：成功 / 警告 / 危险 / 信息 / 弱文本
# 第 8 期 GUI 统一：散落在各页的 #10b981 / #ef4444 / #3b82f6 / #f59e0b 一律走这里，
# 不再在页面里硬编码；新增页面也应只引用 token，不复制色值。
_STATUS_ALIASES: Dict[str, str] = {
    "success": "success",
    "ok": "success",
    "warning": "warning",
    "warn": "warning",
    "danger": "danger",
    "error": "danger",
    "err": "danger",
    "info": "info",
    "weak": "sub",
    "muted": "sub",
    "sub": "sub",
    "up": "up",
    "down": "down",
}

# ---- 规范色板（UPGRADE_PLAN M1.2 指定值）----
# dark 主背景 #1e1e2e、文本 #dcdcdc、上涨 #ff4757、下跌 #2ed573
DESIGN: Dict[str, Dict[str, str]] = {
    "dark": dict(
        bg="#1e1e2e",
        panel="#181825",
        card="#27273a",
        border="#45455f",
        text="#dcdcdc",
        sub="#8b93a7",
        accent="#7aa2f7",
        accent2="#3b82f6",
        up="#ff4757",
        down="#2ed573",
        grid="#2a2a3a",
        row_alt="#23233a",
        row_sel="#33335a",
        badge_bg="#313148",
        chip_bg="#27273a",
        scroll="#45455f",
        warning="#f59e0b",
        # 第 8 期：语义状态色（成功/危险/信息），与旧页面散落色值对齐
        success="#10b981",
        danger="#ef4444",
        info="#3b82f6",
        # Token v2 新增（UX-05）
        radius_sm=6,
        radius_md=8,
        radius_lg=10,
        radius_pill=12,
        space_xs=4,
        space_sm=8,
        space_md=12,
        space_lg=16,
        space_xl=24,
        space_1=1,
        space_2=2,
        space_3=3,
        space_5=5,
        space_6=6,
        space_7=7,
        space_9=9,
        space_10=10,
        space_14=14,
        space_18=18,
        space_20=20,
        space_26=26,
        space_32=32,
        font_caption=12,
        font_body=13,
        font_h3=14,
        font_h2=17,
        font_h1=19,
        elevation_e1="rgba(0, 0, 0, .18)",
        elevation_e2="rgba(0, 0, 0, .28)",
        elevation_e3="rgba(0, 0, 0, .40)",
        chart_series_1="#7aa2f7",
        chart_series_2="#f59e0b",
        chart_series_3="#2ed573",
        chart_series_4="#ff4757",
        chart_series_5="#a78bfa",
        chart_series_6="#22d3ee",
    ),
    "light": dict(
        bg="#f5f7fa",
        panel="#eef2f7",
        card="#ffffff",
        border="#9ca3af",
        text="#1f2937",
        sub="#4b5563",
        accent="#2563eb",
        accent2="#3b82f6",
        up="#ff4757",
        down="#2ed573",
        grid="#d1d5db",
        row_alt="#f8fafc",
        row_sel="#bfdbfe",
        badge_bg="#e2e8f0",
        chip_bg="#ffffff",
        scroll="#94a3b8",
        warning="#b45309",
        # 第 8 期：语义状态色（浅色主题沿用同一语义，仅警告色加深）
        success="#10b981",
        danger="#ef4444",
        info="#3b82f6",
        # Token v2 新增（UX-05）
        radius_sm=6,
        radius_md=8,
        radius_lg=10,
        radius_pill=12,
        space_xs=4,
        space_sm=8,
        space_md=12,
        space_lg=16,
        space_xl=24,
        space_1=1,
        space_2=2,
        space_3=3,
        space_5=5,
        space_6=6,
        space_7=7,
        space_9=9,
        space_10=10,
        space_14=14,
        space_18=18,
        space_20=20,
        space_26=26,
        space_32=32,
        font_caption=12,
        font_body=13,
        font_h3=14,
        font_h2=17,
        font_h1=19,
        elevation_e1="rgba(15, 23, 42, .10)",
        elevation_e2="rgba(15, 23, 42, .14)",
        elevation_e3="rgba(15, 23, 42, .20)",
        chart_series_1="#7aa2f7",
        chart_series_2="#f59e0b",
        chart_series_3="#2ed573",
        chart_series_4="#ff4757",
        chart_series_5="#a78bfa",
        chart_series_6="#22d3ee",
    ),
}

# 常用 token（默认取 dark，供 QSS / 自绘 / 报告导出引用；主题化请走 design_tokens(theme)）
BG: str = DESIGN["dark"]["bg"]
TEXT: str = DESIGN["dark"]["text"]
UP: str = DESIGN["dark"]["up"]
DOWN: str = DESIGN["dark"]["down"]
ACCENT: str = DESIGN["dark"]["accent"]
SUB: str = DESIGN["dark"]["sub"]
BORDER: str = DESIGN["dark"]["border"]
CARD: str = DESIGN["dark"]["card"]


_DEFAULT_PALETTE_SNAPSHOT: Optional[Dict] = None


def design_tokens(theme: str = "dark") -> Dict[str, str]:
    """返回指定主题的规范色板拷贝（不修改原表）。

    参数:
        theme: "dark" / "light"（未知回退 dark）。

    返回:
        dict: 该主题的全部 token。"""
    return dict(DESIGN.get(theme, DESIGN["dark"]))


# ============================================================================
# 样式工具（第 8 期 GUI 统一）
# ----------------------------------------------------------------------------
# 目的：页面不再直接写 ``"color:#ef4444;font-size:12px;"``，而是调用这里；
# 主题切换、字号档位、圆角/间距只改一处即可全站生效。工具保持“薄”，
# 不封装 QWidget，不改变既有控件行为。
# ============================================================================
def token(theme: str, name: str, default: Optional[str] = None) -> str:
    """读取指定主题的单个 token（未知 token 返回 default 或空串）。"""
    tk = DESIGN.get(theme, DESIGN["dark"])
    val = tk.get(name, default)
    return "" if val is None else str(val)


def status_color(kind: str, theme: str = "dark") -> str:
    """语义状态色 → 实际色值。

    参数:
        kind: success/ok、warning/warn、danger/error、info、weak/muted、up/down。
        theme: 主题名。

    返回:
        str: 十六进制色值；未知 kind 回退弱文本色（避免抛异常打断 UI）。
    """
    key = _STATUS_ALIASES.get(str(kind).lower(), "sub")
    return token(theme, key)


def font_size(theme: str = "dark", name: str = "font_body") -> int:
    """字号档位 → px 整数（未知档位回退 font_body）。"""
    tk = DESIGN.get(theme, DESIGN["dark"])
    val = tk.get(name, tk.get("font_body", 12))
    return int(val)


def space(theme: str = "dark", name: str = "space_sm") -> int:
    """间距档位 → px 整数（未知档位回退 space_sm）。"""
    tk = DESIGN.get(theme, DESIGN["dark"])
    val = tk.get(name, tk.get("space_sm", 8))
    return int(val)


def radius(theme: str = "dark", name: str = "radius_md") -> int:
    """圆角档位 → px 整数（未知档位回退 radius_md）。"""
    tk = DESIGN.get(theme, DESIGN["dark"])
    val = tk.get(name, tk.get("radius_md", 8))
    return int(val)


def status_qss(
    kind: str = "weak",
    theme: str = "dark",
    size: str = "font_body",
    weight: Optional[str] = None,
    extra: str = "",
) -> str:
    """生成“状态色 + 字号”的内联样式串（供 QLabel.setStyleSheet 使用）。

    参数:
        kind: 语义状态（见 status_color）。
        theme: 主题名。
        size: 字号档位 token（font_caption/font_body/font_h3/font_h2/font_h1）。
        weight: 可选字重（如 "bold"）。
        extra: 追加的 QSS 片段（如 padding），调用方自行负责合法性。

    返回:
        str: 形如 ``color:#8b93a7;font-size:12px;`` 的样式串。
    """
    qss = f"color:{status_color(kind, theme)};font-size:{font_size(theme, size)}px;"
    if weight:
        qss += f"font-weight:{weight};"
    if extra:
        qss += extra
    return qss


def apply_design(theme: str = "dark", refresh_widgets: bool = True) -> Dict[str, str]:
    """把 DESIGN 注入 widgets.PALETTE，并刷新所有挂接控件主题。

    参数:
        theme: 目标主题。
        refresh_widgets: 是否遍历所有 set_theme 控件刷新（True 时全量刷新）。

    返回:
        dict: 本次应用的 token（便于调用方继续用）。

    副作用:
        - 修改 ``widgets.PALETTE`` 与 ``widgets.THEME``；
        - 遍历顶层控件树调用 ``set_theme``（若 refresh_widgets）。
    """
    global _DEFAULT_PALETTE_SNAPSHOT
    from . import widgets as W

    if _DEFAULT_PALETTE_SNAPSHOT is None:
        _DEFAULT_PALETTE_SNAPSHOT = {k: dict(v) for k, v in W.PALETTE.items()}
    # 1) 注入规范色板（覆盖 widgets.PALETTE 两个主题以保持同步）
    W.PALETTE[theme] = dict(DESIGN.get(theme, {}))
    other_theme = "light" if theme == "dark" else "dark"
    W.PALETTE[other_theme] = dict(DESIGN.get(other_theme, {}))
    W.THEME = theme
    if refresh_widgets:
        _refresh_all_widgets(theme)
    return design_tokens(theme)


def reset_design() -> None:
    """恢复 widgets 原始 PALETTE（回归护栏用，避免设计覆盖影响旧 e2e）。"""
    global _DEFAULT_PALETTE_SNAPSHOT
    if _DEFAULT_PALETTE_SNAPSHOT is None:
        return
    from . import widgets as W

    W.PALETTE = _DEFAULT_PALETTE_SNAPSHOT
    _DEFAULT_PALETTE_SNAPSHOT = None


# ============================================================================
# QSS 单一事实来源（M4-04）
# ----------------------------------------------------------------------------
# 模板中所有核心色均用 $TOKEN$ 占位，由 DESIGN[theme] 注入；交互态（hover/
# pressed/disabled）在模板内固定，不影响基础配色一致性。QSS 控件与自绘控件
# （经 apply_design 注入 widgets.PALETTE）因此同源。字号保留 11/12/13px 三档，
# 供 responsive_layout.scale_qss_fonts 做响应式钳制。
# ============================================================================
_QSS_TEMPLATE = """
/* ===== 基础 ===== */
QWidget { background:$BG$; color:$TEXT$;
    font-family:'SimHei', 'Noto Sans SC', 'Microsoft YaHei', sans-serif; }
QMainWindow { background:$BG$; }
QWidget#central { background:$BG$; }
QWidget#content-panel { background:$BG$; }
QFrame#toolbar { background:$PANEL$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_lg$px; }
QFrame#hsep { background:$GRID$; border:none; }

/* ===== 侧边导航 ===== */
QListWidget#nav { background:$PANEL$; border:none;
    padding-top:$space_10$px; padding-bottom:$space_10$px; outline:0; }
QListWidget#nav::item { color:$SUB$; padding:$space_md$ $space_lg$;
    border-left:$space_3$px solid transparent; margin:$space_2$px $space_sm$px;
    border-radius:$radius_md$px; }
QListWidget#nav::item:hover { background:$CARD$; color:$TEXT$; }
QListWidget#nav::item:selected { background:$CARD$; color:$TEXT$;
    border-left:$space_3$px solid $ACCENT$; }

/* ===== 内容区 ===== */
QStackedWidget { background:$BG$; }

/* ===== UX-61: 页面头部 ===== */
QFrame#page-header { background:$PANEL$; border-bottom:$space_1$px solid $BORDER$; }
QLabel#breadcrumb { color:$TEXT$; font-weight:600; font-size:$font_h3$px; }
QLabel#breadcrumb-sep { color:$SUB$; font-size:$font_body$px; }
QLabel#page-subtitle { color:$SUB$; font-size:$font_body$px; }

/* ===== 文本 ===== */
QLabel { color:$TEXT$; background:transparent; }
QLabel#sub { color:$SUB$; }

/* ===== 按钮 ===== */
QPushButton { background:$ACCENT$; color:#fff; border:$space_1$px solid transparent;
    border-radius:$radius_md$px; padding:$space_sm$px $space_18$px;
    font-size:$font_h3$px; font-weight:bold; }
QPushButton:hover { background:$ACCENT2$; border-color:$ACCENT$; }
QPushButton:pressed { background:$ACCENT2$; padding-top:$space_9$px; padding-bottom:$space_7$px; }
QPushButton:focus { border:$space_1$px solid $ACCENT2$; outline:none; }
QPushButton:disabled { background:$PANEL$; color:$SUB$; border-color:transparent; }
QPushButton#secondary { background:$CARD$; color:$TEXT$; border:$space_1$px solid $BORDER$;
    font-weight:500; }
QPushButton#secondary:hover { background:$PANEL$; border-color:$BORDER$; color:$TEXT$; }
QPushButton#secondary:pressed { background:$PANEL$; }
QPushButton#secondary:focus { border-color:$ACCENT2$; }
QPushButton#primary { background:$ACCENT$; }
QPushButton#primary:hover { background:$ACCENT2$; }
QPushButton#danger { background:#dc2626; }
QPushButton#danger:hover { background:#b91c1c; }
QPushButton#danger:pressed { background:#991b1b; }

/* ===== 输入控件 ===== */
QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit { background:$CARD$;
    border:$space_1$px solid $BORDER$; border-radius:$radius_md$px;
    padding:$space_6$px $space_10$px; color:$TEXT$; font-size:$font_h3$px;
    selection-background-color:$ACCENT$; selection-color:#fff; }
QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover, QLineEdit:hover {
    border-color:$BORDER$; }
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus {
    border:$space_1$px solid $ACCENT2$; background:$CARD$; }
QComboBox::drop-down { border:none; width:$space_20$px; }
QComboBox QAbstractItemView { background:$CARD$; color:$TEXT$;
    selection-background-color:$ACCENT$; selection-color:#fff;
    border:$space_1$px solid $BORDER$; border-radius:$radius_md$px;
    outline:0; padding:$space_xs$px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { width:$space_lg$px; border:none;
    background:transparent; }
QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover { background:$PANEL$; }

/* ===== 表格 ===== */
QTableWidget { background:$CARD$; gridline-color:$GRID$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_lg$px; outline:0; font-size:$font_body$px; }
QTableWidget::item { padding:$space_6$px $space_sm$px; border:none; }
QTableWidget::item:alternate { background:$ROW_ALT$; }
QTableWidget::item:hover { background:$ROW_SEL$; }
QTableWidget::item:selected { background:$ROW_SEL$; color:$TEXT$; }
QHeaderView::section { background:$BADGE_BG$; color:$TEXT$; border:none;
    border-right:$space_1$px solid $BORDER$; border-bottom:$space_1$px solid $BORDER$;
    padding:$space_6$px $space_sm$px; font-weight:600; font-size:$font_body$px; }
QHeaderView::section:hover { background:$ROW_ALT$; color:$TEXT$; }
QHeaderView::down-arrow, QHeaderView::up-arrow { width:$space_10$px; height:$space_10$px; }
QTableCornerButton::section { background:$BADGE_BG$; border:none; }

/* ===== 标签页 ===== */
QTabWidget::pane { border:$space_1$px solid $BORDER$; border-radius:$radius_lg$px;
    top:-$space_1$px; }
QTabBar::tab { background:$PANEL$; color:$SUB$; padding:$space_9$px $space_lg$px;
    margin-right:$space_6$px; border-top-left-radius:$radius_md$px;
    border-top-right-radius:$radius_md$px; }
QTabBar::tab:selected { background:$CARD$; color:$TEXT$; }
QTabBar::tab:hover { color:$TEXT$; }

/* ===== UX-62: 顶部 Tab 导航 ===== */
QTabWidget#top-tabs { background:$PANEL$; border-bottom:$space_1$px solid $BORDER$; }
QTabWidget#top-tabs::pane { border:none; top:0; }
QTabWidget#top-tabs > QTabBar::tab { background:transparent; color:$SUB$;
    padding:$space_6$px $space_md$px; margin-right:$space_2$px;
    border-radius:$radius_md$px; }
QTabWidget#top-tabs > QTabBar::tab:selected { background:$ACCENT$;
    color:#fff; }
QTabWidget#top-tabs > QTabBar::tab:hover { background:$CARD$; color:$TEXT$; }

/* ===== 滚动条 ===== */
QScrollBar:vertical { background:$BG$; width:$space_md$px;
    border-radius:$radius_sm$px; margin=0; }
QScrollBar::handle:vertical { background:$BORDER$; border-radius:$radius_sm$px;
    min-height:$space_32$px; margin:$space_1$px; }
QScrollBar::handle:vertical:hover { background:$SUB$; }
QScrollBar::handle:vertical:pressed { background:$ACCENT$; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height=0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QScrollBar:horizontal { background:$BG$; height:$space_md$px;
    border-radius:$radius_sm$px; margin=0; }
QScrollBar::handle:horizontal { background:$BORDER$; border-radius:$radius_sm$px;
    min-width:$space_32$px; margin:$space_1$px; }
QScrollBar::handle:horizontal:hover { background:$SUB$; }
QScrollBar::handle:horizontal:pressed { background:$ACCENT$; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width=0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background:transparent; }

/* ===== 复选框 ===== */
QCheckBox { color:$TEXT$; spacing:$space_sm$px; background:transparent; }
QCheckBox::indicator { width:$space_lg$px; height:$space_lg$px;
    border-radius:$space_xs$px; border:$space_1$px solid $BORDER$;
    background:$CARD$; }
QCheckBox::indicator:hover { border-color:$ACCENT$; }
QCheckBox::indicator:checked { background:$ACCENT$; border-color:$ACCENT$; }
QCheckBox::indicator:checked:hover { background:$ACCENT2$; }

/* ===== 菜单栏 / 菜单 ===== */
QMenuBar { background:$PANEL$; color:$TEXT$; padding:$space_3$px $space_6$px;
    border-bottom:$space_1$px solid $BORDER$; spacing:$space_2$px; }
QMenuBar::item { background=transparent; padding:$space_6$px $space_14$px;
    border-radius:$radius_sm$px; }
QMenuBar::item:selected { background:$ACCENT$; color:#fff; }
QMenuBar::item:pressed { background:$ACCENT2$; }
QMenu { background:$CARD$; color:$TEXT$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_lg$px; padding:$space_6$px; }
QMenu::item { padding:$space_sm$px $space_26$px $space_sm$px $space_14$px;
    border-radius:$radius_sm$px; }
QMenu::item:selected { background:$ACCENT$; color:#fff; }
QMenu::separator { height:$space_1$px; background:$BORDER$; margin:$space_5$px $space_md$px; }

/* ===== 状态栏 ===== */
QStatusBar { background:$PANEL$; color:$SUB$; border-top:$space_1$px solid $BORDER$;
    padding:$space_5$px $space_md$px; }
QStatusBar::item { border:none; }
#status-dot { color:$UP$; font-weight:bold; font-size:$font_h3$px; }
#status-ver { color:$ACCENT2$; font-weight:bold; font-size:$font_h3$px; padding=0 $space_sm$px; }
QFrame#chip { border-radius:$radius_pill$px; }

/* ===== 设计系统选择器（M4-04 单一事实来源） ===== */
QFrame#card { background:$CARD$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_lg$px; }
QFrame#ai-group { background:$PANEL$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_lg$px; }
QWidget#btn-bar, QFrame#btn-bar { background:transparent; spacing:$space_sm$px; }
QGroupBox#primary { border:$space_1$px solid $ACCENT$; border-radius:$radius_lg$px; }
QWidget#secondary { background:$PANEL$; }

QToolTip { background:$PANEL$; color:$TEXT$; border:$space_1$px solid $BORDER$;
    border-radius:$radius_sm$px; padding:$space_5$px $space_sm$px; }

/* ===== 焦点可见样式（UX-74：键盘导航可辨识） ===== */
/* 通用焦点环：2px 圆角描边，仅键盘导航时显示 */
QPushButton:focus-visible { border:$space_2$px solid $ACCENT2$;
    outline:none; }
QComboBox:focus-visible, QSpinBox:focus-visible, QDoubleSpinBox:focus-visible,
QLineEdit:focus-visible { border:$space_2$px solid $ACCENT2$; outline:none; }
QTableWidget:focus-visible { border:$space_2$px solid $ACCENT2$; }
QListWidget:focus-visible { border:$space_2$px solid $ACCENT2$; }
QTreeWidget:focus-visible, QTreeView:focus-visible, QListView:focus-visible {
    border:$space_2$px solid $ACCENT2$; }
QCheckBox:focus-visible, QRadioButton:focus-visible { outline:$space_2$px solid $ACCENT2$;
    border-radius:$radius_md$px; }
QSlider::handle:focus-visible { border:$space_2$px solid $ACCENT2$; }
QScrollBar::handle:focus-visible { background:$ACCENT2$; }
QMenu:focus-visible { border:$space_1$px solid $ACCENT2$; }
QDialog:focus-visible { border:$space_1$px solid $ACCENT2$; }
QLineEdit:focus-visible { border:$space_2$px solid $ACCENT2$; }
QTextEdit:focus-visible, QPlainTextEdit:focus-visible { border:$space_2$px solid $ACCENT2$; }
QListWidget#nav:focus { border:none; }
QListWidget#nav::item:focus { background:$CARD$; color:$TEXT$;
    border-left:$space_3$px solid $ACCENT2$; }
QTabBar::tab:focus { color:$TEXT$; border:$space_1$px solid $ACCENT2$; border-bottom:none; }
QTabBar::tab:focus-visible { color:$TEXT$; border:$space_2$px solid $ACCENT2$; border-bottom:none; }
"""


def build_qss(theme: str = "dark") -> str:
    """由 DESIGN[theme] token 生成完整 QSS（单一事实来源，M4-04）。

    所有核心色取自 DESIGN[theme]，与自绘控件（经 apply_design 注入的
    widgets.PALETTE）同源；交互态在模板内固定，不影响基础配色一致性。

    参数:
        theme: "dark" / "light"（未知回退 dark）。

    返回:
        str: 可直接 setStyleSheet 的 QSS（含 11/12/13px 三档字号占位）。
    """
    tk = DESIGN.get(theme, DESIGN["dark"])
    mapping = {
        "$BG$": str(tk["bg"]),
        "$TEXT$": str(tk["text"]),
        "$PANEL$": str(tk["panel"]),
        "$BORDER$": str(tk["border"]),
        "$GRID$": str(tk["grid"]),
        "$SUB$": str(tk["sub"]),
        "$CARD$": str(tk["card"]),
        "$ACCENT$": str(tk["accent"]),
        "$ACCENT2$": str(tk["accent2"]),
        "$DOWN$": str(tk["down"]),
        "$UP$": str(tk["up"]),
        # Token v2 新增（UX-05）
        "$radius_sm$": str(tk["radius_sm"]),
        "$radius_md$": str(tk["radius_md"]),
        "$radius_lg$": str(tk["radius_lg"]),
        "$radius_pill$": str(tk["radius_pill"]),
        "$space_xs$": str(tk["space_xs"]),
        "$space_sm$": str(tk["space_sm"]),
        "$space_md$": str(tk["space_md"]),
        "$space_lg$": str(tk["space_lg"]),
        "$space_xl$": str(tk["space_xl"]),
        "$space_1$": str(tk["space_1"]),
        "$space_2$": str(tk["space_2"]),
        "$space_3$": str(tk["space_3"]),
        "$space_5$": str(tk["space_5"]),
        "$space_6$": str(tk["space_6"]),
        "$space_7$": str(tk["space_7"]),
        "$space_9$": str(tk["space_9"]),
        "$space_10$": str(tk["space_10"]),
        "$space_14$": str(tk["space_14"]),
        "$space_18$": str(tk["space_18"]),
        "$space_20$": str(tk["space_20"]),
        "$space_26$": str(tk["space_26"]),
        "$space_32$": str(tk["space_32"]),
        "$font_caption$": str(tk["font_caption"]),
        "$font_body$": str(tk["font_body"]),
        "$font_h3$": str(tk["font_h3"]),
        "$font_h2$": str(tk["font_h2"]),
        "$font_h1$": str(tk["font_h1"]),
        "$elevation_e1$": str(tk["elevation_e1"]),
        "$elevation_e2$": str(tk["elevation_e2"]),
        "$elevation_e3$": str(tk["elevation_e3"]),
        "$chart_series_1$": str(tk["chart_series_1"]),
        "$chart_series_2$": str(tk["chart_series_2"]),
        "$chart_series_3$": str(tk["chart_series_3"]),
        "$chart_series_4$": str(tk["chart_series_4"]),
        "$chart_series_5$": str(tk["chart_series_5"]),
        "$chart_series_6$": str(tk["chart_series_6"]),
        # 表格专用占位（G-UI 浅色适配）
        "$ROW_SEL$": str(tk["row_sel"]),
        "$ROW_ALT$": str(tk["row_alt"]),
        "$BADGE_BG$": str(tk["badge_bg"]),
        "$SCROLL$": str(tk["scroll"]),
    }
    qss = _QSS_TEMPLATE
    for ph, val in mapping.items():
        qss = qss.replace(ph, val)
    if "$" in qss:
        # 安全护栏：若有占位未替换，抛出以便及时发现模板/映射不一致
        import re as _re

        _left = _re.findall(r"\$[A-Za-z0-9_]+\$", qss)
        raise ValueError(f"QSS 模板存在未替换占位符：{_left}")
    return qss


def build_table_qss(theme: str = "dark", row_h: int = 30) -> str:
    """生成表格专属 QSS（表头背景/分隔线、行高、隔行色、hover、选中、排序箭头）。

    供 DataGrid / RankTable 复用，消除各自手写 QSS 与全局模板不一致。

    参数:
        theme: "dark" / "light"。
        row_h: 默认行高（px）。

    返回:
        str: 可直接 setStyleSheet 的表格 QSS。
    """
    tk = DESIGN.get(theme, DESIGN["dark"])
    row_alt = str(tk["row_alt"])
    row_sel = str(tk["row_sel"])
    badge = str(tk["badge_bg"])
    border = str(tk["border"])
    grid = str(tk["grid"])
    card = str(tk["card"])
    text = str(tk["text"])
    sub = str(tk["sub"])
    accent2 = str(tk["accent2"])
    scroll = str(tk["scroll"])
    fb = int(tk["font_body"])
    return f"""
QTableWidget {{ background:{card}; gridline-color:{grid};
    border:1px solid {border}; border-radius:{tk['radius_lg']}px; outline:0;
    font-size:{fb}px; }}
QTableWidget::item {{ padding:4px 8px; border:none; }}
QTableWidget::item:alternate {{ background:{row_alt}; }}
QTableWidget::item:hover {{ background:{row_sel}; }}
QTableWidget::item:selected {{ background:{row_sel}; color:{text}; }}
QHeaderView::section {{ background:{badge}; color:{text}; border:none;
    border-right:1px solid {border}; border-bottom:1px solid {border};
    padding:5px 8px; font-weight:600; font-size:{fb}px; }}
QHeaderView::section:hover {{ background:{row_alt}; color:{text}; }}
QHeaderView::down-arrow, QHeaderView::up-arrow {{ width:10px; height:10px; }}
QTableCornerButton::section {{ background:{badge}; border:none; }}
QScrollBar:vertical {{ background:transparent; width:8px; border-radius:4px; margin:0; }}
QScrollBar::handle:vertical {{ background:{scroll}; border-radius:4px; min-height:24px; margin:1px; }}
QScrollBar::handle:vertical:hover {{ background:{sub}; }}
QScrollBar::handle:vertical:pressed {{ background:{accent2}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height:0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background:transparent; }}
"""


def _refresh_all_widgets(theme: str) -> None:
    """遍历 QApplication 所有顶层窗口与子控件，调用其 set_theme（若有）。"""
    try:
        from PyQt6.QtWidgets import QApplication, QWidget
    except Exception:
        return
    app = QApplication.instance()
    if app is None:
        return
    for top in app.allWidgets():
        try:
            if isinstance(top, QWidget) and hasattr(top, "set_theme"):
                top.set_theme(theme)
        except Exception:
            continue


__all__.append("_refresh_all_widgets")
