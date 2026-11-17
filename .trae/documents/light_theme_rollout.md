# 浅色主题完整替换实施方案

## Context（为什么改）

项目 GUI 主题架构已成熟：`futures_quant/ui/design_system.py` 定义了 `DESIGN["dark"]` 与 `DESIGN["light"]` 双主题 token；`build_qss(theme)` 由 token 动态生成完整 QSS（单一事实来源）；`main_window._apply_theme()`（L1521-1598）经 `apply_design(theme, refresh_widgets=True)` 全量刷新所有带 `set_theme` 的控件，`_toggle_theme()`（L1514）支持 Ctrl+T 切换并持久化。

**但当前默认主题为 dark**：`settings.py:87`、`widgets.py:136`、`main_window.py:127`、`config/settings.json` 全部回退/默认为 `"dark"`。用户要求将 GUI 完整替换为浅色主题作为默认，保留布局/交互/功能不变，仅换视觉，且满足 WCAG 对比度、无深色残留、可维护可扩展。

探针实测已确认：浅色 token 对比度全部达标（text/bg 13.68、sub/bg 4.50、text/card 14.68、sub/card 4.83、accent/白字 5.17，均 ≥4.5 AA）；`build_qss("light")` 生成正确、无深色残留、无占位符残留。

**剩余问题**：8 个文件存在浅色下不可读的硬编码前景色（`#94a3b8/#8b93a7/#64748b/#1a1d27/#e5e7eb`，浅底对比度 2.1~3.3），其中 `diagnostics_dialog.py` 的 `_palette()` 完全静态写死、不随主题切换。此外 `config/style.qss` 是运行时快照（`_write_style_snapshot` 每次覆盖写），非运行时依赖，需同步为 light 生成值。

## 目标

1. 默认主题由 dark → light（新用户默认浅色；已有 dark 配置用户不强制迁移，保留偏好）。
2. 修复 8 个文件浅色下不可读的硬编码前景色，全部 token 化。
3. 补齐 `diagnostics_dialog` 的 set_theme 主题切换能力。
4. 新增单元测试 + offscreen 冒烟，输出适配验证报告。

## 改动清单

### A. 默认主题切换（4 处，保持一致）
- `futures_quant/config/settings.py:87`：`theme: str = "dark"` → `"light"`（全新配置默认）。
- `futures_quant/ui/widgets.py:136`：`THEME = "dark"` → `"light"`（模块级兜底）。
- `futures_quant/ui/main_window.py:127`：`self.config.get("ui.theme", "dark")` → 回退 `"light"`（首次启动无 settings.json 分支）。
- `config/settings.json:3`：`"ui": {"theme": "dark"}` → `"light"`（同步默认值）。
- 取舍：不改写已有用户的 dark 配置（`ConfigManager` 有值即跳过默认），仅在配置缺失时回落 light。

### B. 硬编码前景色 token 化（8 文件）
统一改法：用 `pal()` / `PALETTE[THEME]` / `design_tokens(theme)` 取 token 替换固定色。`#94a3b8/#8b93a7/#64748b` → `p["sub"]`；`#1a1d27`（深底徽章/边框）→ `p["border"]` 或语义色；`#22c55e/#ef4444` 涨跌 → `p["down"]/p["up"]`。

1. `attribution_dialog.py`
   - L207 `set_metric` 默认 `color="#e5e7eb"` → `None`（回落已有 `pal()["text"]` 逻辑）。
   - L410/L420/L438 涨跌/零轴 `#22c55e/#ef4444/#8b93a7` → `p["up"]/p["down"]/p["sub"]`。
   - `set_theme` 已存在（L225），自动刷新。
2. `pages.py`
   - L2290 `mut_c="#94a3b8"` → `p["sub"]`（该函数已解构 `p=pal()`）。
   - L2617 `_rc()` 返回 `#94a3b8` → `pal()["sub"]`。
3. `predict_ops_page.py`
   - L569/L840/L1619/L3249 占位弱文本 `#94a3b8/#64748b` → `p["sub"]`。
   - L1576-1580 表格前景 `#22c55e/#3b82f6/#64748b` → `p["up"]/p["accent"]/p["sub"]`。
   - L1672/L2452 徽章 `#1a1d27` → `p["danger"]`/`p["text"]`；L3105/L3281 边框 `#1a1d27`、L3235/L3312 `#2a2e3a` → `p["border"]/p["panel"]`。
4. `screening_page.py`
   - L765 提示 `#94a3b8` → `PALETTE[THEME]["sub"]`。
   - L728 `#64748b` → `PALETTE[THEME]["sub"]`。
   - L561 `_tier_color` 硬编码 `#3b82f6` → `PALETTE[THEME]["accent"]`。
5. `market_overview_page.py`
   - L2103/L2112 HTML `#94a3b8` → `p["sub"]`（该函数已解构 `p=pal()`）。
6. `backtest_page.py`
   - L2126 默认参数基准线 `#94a3b8` → `p["sub"]` 或 `token(theme,"chart_series_1")`。
7. `diagnostics_dialog.py`
   - L356-367 `_palette()` 改签名 `_palette(theme="dark")`，内部用 `design_tokens(theme)` 映射 `bg/text/muted→sub/ok→success/warn→warning/fail→danger/border/card`。
   - `DiagnosticsDialog` 新增 `self._theme` + `set_theme(t)`（调 `_build` 重着色或局部刷新）；`_build` 内 `p = _palette(self._theme)`。
   - 保持旧调用兼容：无参 `_palette()` 默认 dark 不变。

### C. config/style.qss 快照
- 运行期由 `_apply_theme` 的 `_write_style_snapshot(qss)` 覆盖写为 light 生成值（人工审阅快照）。无需改代码，验证时确认该文件为 light 色值。

### D. 验证
1. 新增 `tests/unit/test_light_theme_default.py`：断言 `UIConfig().theme=="light"`、`widgets.THEME=="light"`、light token WCAG 对比度 ≥4.5（相对亮度公式）、`build_qss("light")` 无 `$...$` 残留、`diagnostics_dialog._palette("light")` 返回 light 色值。
2. 新增 `tests/e2e/test_light_theme_smoke.py`：`QT_QPA_PLATFORM=offscreen` 构建 `MainWindow` 强制 `theme="light"` + `_apply_theme()`，遍历 `app.allWidgets()` 断言无深色 `#1e1e2e/#181825/#27273a` 残留、无崩溃。
3. 运行 `scripts/acceptance.py`（只读验证，确认既有回归不破坏）。
4. 生成 `docs/diagnosis/phase8_light_theme_rollout.md`：按「文件:行 → 痛点 → 改法 → 验证」记录，附探针实测对比度表、offscreen 截图、人工复查点清单。

## 人工复查点（不改代码，仅记录）
- K线涨跌色 `up=#ff4757`/`down=#2ed573` 在白卡上对比度约 3.3/2.1（仅达非文本标准），建议蜡烛加白描边——本轮仅记录，不擅自改图表内核。
- `#status-dot` 用 `$UP$` 在浅底对比约 3.3，可改 `danger` 语义——记录待确认。
- 图表 grid `#e5e7eb`、`QHeaderView::section` panel 底、菜单 hover 蓝底白字——记录。

## 约束遵守
- 仅改 `futures_quant/ui/`、`futures_quant/config/`、`config/settings.json`、`tests/`、`docs/`；不触碰 backtest/core/data/storage/ai/strategy。
- 不改业务逻辑、不改版本号、不删文件、不装依赖、不联网、全程无 git 写操作。
