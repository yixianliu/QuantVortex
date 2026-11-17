# 修复 qFatal(0xC0000409) 析构缺陷 —— MainWindow Qt 资源泄漏

## Context（为什么做）

用户已选择"深入定位析构缺陷并修复"。经本轮决定性实验，qFatal 根因已完整确认：

- **现象**：全量 unit 测试在第 43%（`test_m4_01.py`）进程被 `0xC0000409` 硬终止，junit 未落盘 → acceptance.py 回读旧 junit → 虚假 FAIL。
- **与主题无关**：dark 主题、minimal 平台、禁用 `_apply_theme`/`_setup_tray`/`provide` 均仍崩。
- **与平台无关**：offscreen / minimal 均第 8 个窗口崩。

### 决定性证据链（本会话实验）

| 实验 | 结果 | 结论 |
|---|---|---|
| 强制 `sendPostedEvents(DeferredDelete)` 连续构造 | win0 成功，win1 构造即崩 | 强制析构时机触发崩溃 |
| `del w0 + gc.collect()` 自然析构后 win1 构造 | **exit=0，成功** | 单次析构是安全的 |
| 自然析构连续 12 个窗口 | win0..7 成功，win8 崩 | 累积约 8 窗口仍崩 = 资源泄漏 |
| `_leak_trace` 单窗口构造/析构后 `allWidgets` | 构造后 516，**析构后仍 516（0 释放）** | 窗口及 515 个子 widget 完全未释放 |
| `_referrer_trace` / `_cell_trace` | 存活 MainWindow 1 个，被 **6 个 lambda 闭包 + 1 个绑定方法 + 2 个列表**强引用 | 闭包持有 self，Qt C++ 信号槽绕过 Python GC |

### 根因

MainWindow 构造时创建的 **lambda 闭包 / 绑定方法** 持有 `self` 强引用：
- `_setup_shortcuts` 的 7 个 `QShortcut.activated.connect(lambda...)`
- `__init__` 的 `_session_timer`/`_status_log_timer` `timeout.connect(lambda: self...)`
- `_build_menu` 的菜单 `action.triggered.connect(lambda...)`
- `_switch` / 导航 `currentRowChanged.connect`
- `_run_worker`/`_run_mdm_init` 的 worker 回调 `finished/error/...connect(_safe_remove / lambda...)`
- `_on_drift_alert` 绑定方法，被 `DriftMonitor(notify_fn=...)` 持有
- `_connect_screen_changes` 连接的 QScreen 信号

Qt 的 C++ 信号槽**从 C++ 侧持有这些 Python callable**（绕过 Python GC 的环回收），因此 `close()` + `deleteLater()` + `del` + `gc.collect()` 都无法释放窗口。每窗口泄漏约 516 个 widget（含 MainWindow），累积约 8 个窗口（约 4000+ widget）后 Qt C++ 堆损坏 → `qFatal(0xC0000409)`。

## 修复方案

在 `futures_quant/ui/main_window.py` 的 `closeEvent` 中新增 `_teardown_signals()` 调用，显式断开所有 Qt 信号连接、停止定时器，**打断引用环**，使窗口可被 Python GC 真正回收。

### 修改文件

**`futures_quant/ui/main_window.py`**（唯一业务代码改动）

1. **`closeEvent`（L1187-1204）**：在 `super().closeEvent(event)` 前插入 `self._teardown_signals()`。

2. **新增方法 `_teardown_signals(self)`**（放在 `closeEvent` 之后）：
   ```python
   def _teardown_signals(self) -> None:
       """析构前断开所有 Qt 信号连接、停止定时器，打破闭包引用环。

       背景：MainWindow 构造时创建的 lambda/绑定方法（QTimer.timeout、QShortcut.activated、
       菜单 action.triggered、worker 回调、QScreen.geometryChanged、DriftMonitor.notify_fn）
       持有 self 强引用；Qt 的 C++ 信号槽从 C++ 侧持有这些 Python callable（绕过 Python
       GC 的引用环回收），导致窗口及其约 516 个子 widget 无法释放，累积约 8 个窗口后
       Qt C++ 堆损坏 → qFatal(0xC0000409)。显式断开信号后 PyQt6 释放对 slot 的 Python
       引用，打破引用环，窗口可被 GC 真正回收。
       """
       # 1. 停止并断开全部 QTimer
       for name in (
           "_clock", "_session_timer", "_status_log_timer",
           "_db_maintenance_deferred", "_connect_deferred",
           "_mdm_init_deferred", "_store_init_deferred",
       ):
           t = getattr(self, name, None)
           if t is not None:
               try: t.stop()
               except Exception: pass
               try: t.timeout.disconnect()
               except Exception: pass

       # 2. 断开 DriftMonitor 回调（防已销毁窗口被 notify_fn 调用）
       mon = getattr(self, "drift_monitor", None)
       if mon is not None:
           try: mon.stop()
           except Exception: pass
           try: mon.notify_fn = None
           except Exception: pass

       # 3. 断开应用级共享 QScreen 信号（窗口析构后 QScreen 不再触发）
       try:
           app = QApplication.instance()
           if app is not None:
               screen = app.primaryScreen()
               if screen is not None:
                   screen.geometryChanged.disconnect(self._on_screen_changed)
                   screen.virtualGeometryChanged.disconnect(self._on_screen_changed)
       except Exception:
           pass

       # 4. 断开托盘信号
       tray = getattr(self, "_tray", None)
       if tray is not None:
           try: tray.activated.disconnect()
           except Exception: pass

       # 5. 断开导航 / 页签信号
       for obj in (getattr(self, "nav", None),):
           if obj is not None:
               try: obj.currentRowChanged.disconnect()
               except Exception: pass
       try:
           if getattr(self, "_top_tabs", None) is not None:
               self._top_tabs.tabBar().currentChanged.disconnect()
       except Exception:
           pass

       # 6. 断开 worker 回调并清空存活列表
       for w in list(getattr(self, "_workers", [])):
           for sig in ("finished", "error", "interrupted", "progress", "timeout", "connect_ready"):
               try: getattr(w, sig).disconnect()
               except Exception: pass
       self._workers = []

       # 7. 断开全部 QShortcut 与菜单 action（兜底，覆盖 _setup_shortcuts/_build_menu）
       for child in self.findChildren(QObject):
           try: child.disconnect()
           except Exception: pass
   ```

   > **需在文件顶部 import**：`from PyQt6.QtCore import QObject`（当前从 QtCore 只导入了 `Qt, QTimer, QDateTime`）。

3. **`_on_drift_alert` 防御**：该绑定方法被 DriftMonitor 持有，`_teardown_signals` 中 `mon.notify_fn = None` 已切断；同时在 `_on_drift_alert`（L604）开头加 `if getattr(self, "_destroyed", False): return` 兜底（可选，防御性）。

### 修复原理

断开信号后，PyQt6 的 SIP 释放对 Python slot（lambda/绑定方法）的引用 → 引用计数下降 → lambda 不再持有 self → `self` 引用环被打破 → `gc.collect()` 可真正回收窗口及其 516 个子 widget。这是**打破"Qt C++ 信号槽持有 Python callable"这一绕过 GC 的环**的关键。

## 不改动（遵守项目约束）

- 不改 `backtest/`、`core/`、`data/`、`storage/`、`ai/`、`strategy/` 目录
- 不改版本号、不删文件、不装依赖、不联网、不做任何 git 写操作
- `tests/conftest.py` 与 `tests/unit/contracts/test_ux_contracts.py` 的现有修复（session 级 qapp、函数级 `_qt_top_level_cleanup`、`w.close()`）**保留**，它们是配套的正确清理

## 验证

1. **单元级复现脚本**（`outputs/` 下诊断脚本，非交付物）：
   - `_win12_gc.py`（自然析构连续 12 窗口）应能 **win0..11 全成功，exit=0**（修复前 win8 崩）
   - `_leak_trace.py`（单窗口析构后 allWidgets）应显示 **delta≈0**（修复前 delta=516）
2. **最小崩溃链**（此前稳定复现 EXIT=-1073740791）：
   `tests/unit/contracts/test_ux_contracts.py tests/unit/test_backtest_broker_slip_atr_ratio.py tests/unit/test_m3_10.py tests/unit/test_m4_01.py` → **EXIT=0**
3. **全量 unit**：`pytest tests/unit -q --tb=short`（或带 verbose 重定向 outputs）→ 无 qFatal、junit 正常落盘
4. **完整验收**：`python scripts/acceptance.py` → 退出码 0，unit/e2e/锚点/性能/GUI 全 PASS
5. **回填报告** `docs/diagnosis/phase8_light_theme_rollout.md` §3.3 最终结论
