"""M1-10 pytest 全局钩子：统一路径 / 环境变量。

职责：
    1) 把项目根注入 ``sys.path``，让 tests 下的测试文件不必再各自 ``sys.path.insert``；
    2) 将 Windows 临时目录指向项目内 ``.pytest_tmp``（沙箱 ``E:\\Temp`` 极慢）；
    3) 若 tests/e2e 目录存在，默认注入 ``QT_QPA_PLATFORM=offscreen``，
       保证无头环境下所有 PyQt6 UI 测试可跑。

设计取舍：
    - ``setdefault`` 而非强制覆盖：允许外部脚本 / 用户 shell 显式覆盖（例如本地开发时
      想让窗口显示就用 ``QT_QPA_PLATFORM=windowspytest`` 覆盖）；
    - ``pytest_configure`` 钩子只做轻量环境准备，不注册任何 fixture；
    - 不做任何项目语义判断（"当前跑的是 e2e 还是 unit"），因为
      pytest 无法在 collect 前区分。改为"e2e 目录存在就设 offscreen"——
      unit 测试一般不引 Qt，就算引了 offscreen 也无副作用。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# 修复 qFatal(0xC0000409)：app 级 _GestureFilter 基类。放模块顶层 import，
# 保证类定义时 QObject 可用（PyQt6 无头测试环境已安装）。
from PyQt6.QtCore import QObject  # noqa: E402

# ---------------------------- 路径 ----------------------------
_TESTS_DIR = Path(__file__).resolve().parent
ROOT = _TESTS_DIR.parent  # 项目根

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ---------------------- Qt 早期初始化（根治 qFatal） ----------------------
# 修复 qFatal(0xC0000409) 决定性根因（探35 实验确认）：
# `python -m pytest` 在**收集阶段** import 测试模块 → import
# `futures_quant.ui.main_window` 等模块时，模块顶层会创建 Qt 对象（QWidget /
# QPixmap / 布局单例等）。若此时 QApplication 尚未创建，这些 Qt 对象绑定到
# 错误的 Qt 单例（无 app 状态），后续构造 MainWindow 时 QGestureManager 访问
# 这些过早初始化的对象 → use-after-free → qFatal(0xC0000409)。
#
# 对照实验（探35）：python 脚本**先建 QApplication 再 pytest.main()** 跑同一
# 隔离测试 → rc=0 不崩；而 `python -m pytest`（收集时无 app）→ 必崩。
# 故必须在 pytest 收集**任何测试模块之前**、在 `futures_quant.ui` 被 import
# 之前，创建 QApplication。
#
# 注意：此处创建的是**首个** QApplication（C++ 单例）。session `qapp` fixture
# 复用 `QApplication.instance()`，不会重复创建，也不会因 GC 被回收
# （session 级引用 + 此处模块级引用双重持有，保证 C++ 单例活到会话结束）。
try:
    if os.environ.get("QT_QPA_PLATFORM", "offscreen") == "offscreen":
        from PyQt6.QtWidgets import QApplication as _EarlyQApp

        if _EarlyQApp.instance() is None:
            _early_app = _EarlyQApp([])
            # 持有模块级强引用，防止被 GC 回收导致 C++ 单例提前销毁
            globals()["_QV_EARLY_APP"] = _early_app
except Exception:  # noqa: BLE001
    # 非 Qt 环境（如 CI 无 PyQt6）下静默跳过，不影响纯逻辑测试
    pass

# ------------------------- 环境变量 ---------------------------
# Windows 沙箱环境 E:\Temp 极慢，改用项目内 .pytest_tmp
_pytest_tmp = ROOT / ".pytest_tmp"
try:
    _pytest_tmp.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # 只读文件系统时不影响测试，交给 pytest 默认 TMPDIR

for _var in ("TMP", "TEMP", "TMPDIR"):
    os.environ.setdefault(_var, str(_pytest_tmp))

# e2e 目录存在 → 默认 offscreen。用户可用 shell 环境变量覆盖。
if (_TESTS_DIR / "e2e").is_dir():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# --------------------------- Qt 生命周期 ---------------------------
# 阶段 3/8 修复 0xC0000409（qFatal）原生崩溃：unit 目录同样有 module-scoped
# Qt fixture（如 test_m4_01 的 app fixture）会创建 QApplication，若模块测试结束
# 后唯一 Python 引用被 GC 释放，Qt 的 C++ 单例随之销毁；后续模块再构造 QWidget
# 会在“无 QApplication”状态下直接 qFatal，进程以 0xC0000409 退出，junitxml 未落盘。
# 该 session 级 autouse fixture 持有引用，保证 C++ 单例活到整个会话结束，
# 与 tests/e2e/conftest.py 的 qapp 强引用策略一致。


class _GestureFilter(QObject):
    """app 级 QEventFilter：拦截 Gesture / GestureOverride 事件，阻断处理。

    修复 qFatal(0xC0000409) 死结：QGestureManager（Qt 单例）下手势对象
    （QPanGesture 等）在 widget 析构后**悬空**（target widget 已析构，但
    手势对象仍被 QGestureManager 硬引用持有）。QGestureManager 处理这些
    悬空手势的 Gesture 事件时访问已析构的 target → use-after-free →
    qFatal(0xC0000409)。

    已试方案均无效：
      · removePostedEvents(None,0)：手势不在全局事件队列，清不掉；
      · deleteLater 手势对象：QGestureManager 内部硬引用，下一轮事件循环
        访问已析构手势 → 立即 0xC0000005（严重回归，已回退）；
      · ungrabGesture：Qt 内部仍硬引用，无效。

    本过滤器在 ``QApplication.notify`` 层拦截所有 Gesture / GestureOverride
    事件并返回 True（不派发给目标 widget），从源头阻断 QGestureManager 访问
    悬空 target。offscreen 测试无真实触摸输入，拦截不影响测试语义。
    """

    def eventFilter(self, obj, event):
        try:
            et = event.type()
            from PyQt6.QtCore import QEvent as _QE
            if et in (_QE.Type.Gesture, _QE.Type.GestureOverride):
                return True  # 阻断派发，防 QGestureManager 访问悬空 target
        except Exception:  # noqa: BLE001
            pass
        return False


@pytest.fixture(scope="session", autouse=True)
def qapp():
    """整个测试会话共享唯一 QApplication（防止模块切换时 C++ 单例被 GC 回收）。

    修复 qFatal(0xC0000409) 背景（本会话实验确认，**保留 session 级单 app**）：
    QGestureManager（Qt 单例）下累积的 QPanGesture **永不释放**且**不可安全清理**——
       · 不可 deleteLater（QGestureManager 内部硬引用 → 0xC0000005 立即崩）；
       · 不可 ungrabGesture（Qt 内部注册与 ungrab 非同一套，无效）；
       · 不可删除 QGestureManager 本身（Qt 内部单例 → 0xC0000005）；
       · 不可 removePostedEvents（手势不在全局事件队列）；
       · 不可销毁/重建 QApplication（**实测 module 级 app 全量崩 0xC0000005**，
         销毁旧 app 时 Qt 内部访问已清理状态，比 qFatal 更严重）。
    因此保持 session 单 app，手势累积问题交由「每测试大 widget 构造前清空
    全部 pending 事件 + 测试析构后强制回收」缓解（见各测试文件内的修复）。
    """
    # 修复 qFatal(0xC0000409)（探24 验证用）：QV_SKIP_SESSION_QAPP=1 时不建
    # session 单例，让各测试文件的 module app fixture 自行新建独立 app
    # （每个文件独立 QApplication 生命周期，隔离 QGestureManager 手势累积）。
    # 供分片子进程使用：子进程无需 session 单例，文件级独立 app 更安全。
    if os.environ.get("QV_SKIP_SESSION_QAPP") == "1":
        yield None
        return
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    # 修复 qFatal(0xC0000409)：安装 app 级 QEventFilter 拦截全部手势事件，
    # 阻断 QGestureManager 处理悬空手势（target 已析构）时访问已析构对象。
    # 返回 True 不派发 → QGestureManager 不触碰悬空 target → 消除 qFatal。
    # QV_NO_GESTURE_FILTER=1 时跳过（探25 验证 _GestureFilter 是否崩溃共因）。
    _gf = None
    if os.environ.get("QV_NO_GESTURE_FILTER") != "1":
        _gf = _GestureFilter()
        app.installEventFilter(_gf)
        # 强引用过滤器（installEventFilter 是 C++ 弱引用，Python 端须持有）
        app._qv_gesture_filter = _gf  # type: ignore[attr-defined]
    yield app
    # 不在 fixture 内 quit()/析构：Qt 顶层对象由解释器退出时统一回收。


@pytest.fixture(scope="function", autouse=True)
def _qt_top_level_cleanup():
    """每个测试结束后销毁**本次测试期间新增**的 Qt 顶层窗口。

    阶段 3/8 排查 qFatal（0xC0000409）时发现：某些测试（如
    ``contracts/test_ux_contracts.py`` 的 ``test_nav_has_accessible_name`` /
    ``test_nav_has_whats_this``）构造 ``MainWindow`` 后仅 ``deleteLater()``
    而未 ``close()``，窗口对象并未真正销毁；在完整顺序下这些窗口跨测试
    累积，当后续模块（如 test_m4_01）再构造新窗口时触发 Qt 原生崩溃。

    该 fixture 在**每个测试结束**后强制关闭并销毁顶层 QWidget。但只关闭
    **本测试开始前尚不存在的**顶层窗口，避免误伤 module-scoped fixture
    复用的窗口（如 ``test_m4_01.win``）：若提前 ``close()`` 触发
    ``MainWindow._teardown_signals`` 断开其内部信号，后续复用该窗口的
    测试将因导航信号已断而页面切换失效。

    记录测试前的窗口快照 → 测试后只清理增量，兼顾「阻断残留累积」与
    「不破坏跨测试复用的 module-scoped 窗口」。
    """
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        yield
        return
    before = set(id(w) for w in app.topLevelWidgets())
    yield
    from PyQt6.QtCore import QEvent
    from PyQt6.QtCore import QObject as _QObject

    for w in list(app.topLevelWidgets()):
        if id(w) in before:
            continue  # 本测试开始前已存在（module-scoped 复用窗口），跳过
        try:
            # 修复 qFatal(0xC0000409)：强制析构前必须先断开窗口的闭包信号环。
            # MainWindow 的 _teardown_signals 断开 QTimer/DriftMonitor/导航/页签
            # 等回调闭包（闭包持有 self → Python 引用环）。若不断开，sendPostedEvents
            # 强制析构 C++ 对象时，析构序列访问仍被 Python 引用环持有的子对象 →
            # 已部分析构对象被再次访问 → qFatal(0xC0000409)。hasattr 兜底非
            # MainWindow 的顶层窗口（无该方法）。
            td = getattr(w, "_teardown_signals", None)
            if callable(td):
                td()
            # 递归断开顶层窗口全部子对象的信号连接（页面/对话框内 C++ 信号槽
            # 持有 Python callable 闭包，绕过 Python GC，必须显式 disconnect，
            # 否则强制析构时 C++ 槽回调访问已析构对象）。用 findChildren 枚举
            # 前先断开自身，再处理子对象。
            try:
                for child in w.findChildren(_QObject):
                    try:
                        child.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                pass
            w.close()
            w.deleteLater()
            # 修复 qFatal(0xC0000409)：deleteLater 后立即清空全部 pending 事件
            # （Timer / LayoutRequest / Polish / Show / MetaCall 等，指向 w 及其
            # 子对象）。这些事件若在 w 真正析构后仍留在队列，processEvents 处理
            # 时会访问已析构 C++ 对象 → use-after-free → qFatal(0xC0000409)。
            # removePostedEvents(None, 0) 会连同刚入队的 DeferredDelete 一起移除，
            # 故随后重新 deleteLater() 重新入队，确保窗口仍被真正析构。
            try:
                from PyQt6.QtCore import QCoreApplication as _QCA

                _QCA.removePostedEvents(None, 0)
                w.deleteLater()
            except Exception:  # noqa: BLE001
                pass
        except Exception:
            pass
    # 先 flush 挂起事件（LayoutRequest / Polish / Show 等），避免它们与
    # DeferredDelete 析构竞争：子 widget 的 pending 事件在析构序列中触发会
    # 访问已部分析构对象 → qFatal(0xC0000409)。flush 后事件队列为空，
    # DeferredDelete 析构才真正安全（验证：析构前 20 轮 processEvents，
    # 10 次构造-析构全部成功且残留=0）。
    app.processEvents()
    # 真正析构本测试期间新建的窗口：处理 DeferredDelete 队列。
    # 关键：MainWindow._teardown_signals 已断开闭包引用环，故强制析构安全。
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    # 修复 qFatal(0xC0000409)：持有 QWidget 的 Python 局部变量（测试内
    # w=MainWindow() / page=PredictOpsPage() 等）会阻止 deleteLater+
    # sendPostedEvents 真正析构 C++ 对象（sendPostedEvents 仅对无 Python
    # 引用的对象生效）。gc.collect() 释放这些 Python 引用后，C++ 对象才可
    # 被 DeferredDelete 析构；否则每窗口残留 2~4 个孤儿 QLabel 线性累积
    # （0→2→4→…→14），触发 Qt 堆损坏 → qFatal。验证：析构后 gc.collect()
    # + 多轮 sendPostedEvents 使 allWidgets 恒定回 2（Qt 常驻池），泄漏归零。
    # 先 gc.collect 释放 Python 引用环（闭包信号 / 测试局部变量），
    # 再补一轮 sendPostedEvents 析构刚被释放的 C++ 对象。
    import gc as _gc
    _gc.collect()
    for _ in range(3):
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    # 修复 qFatal(0xC0000409)：清**无 parent 的孤儿 QObject**（孤立 QTimer /
    # 孤立 QLabel / 信号代理等）。这些对象被 C++ 信号槽持有的 Python callable
    # 闭包绕过 Python GC（非可追踪强引用），gc.collect 打不破 → obj 残留线性
    # 累积（7→8→20…）→ 构造大页面时 Qt 堆损坏 → qFatal。只处理 parent() is
    # None 的真孤儿（复用窗口 / 页面子对象有 parent，不误伤）：断开信号 +
    # deleteLater + sendPostedEvents 强制析构。
    #
    # 注：**不可**清理挂在 QGestureManager（Qt 单例）下的 QPanGesture——实测
    # deleteLater 它们会因 QGestureManager 内部硬引用在下一轮事件循环访问已
    # 析构对象 → 立即 0xC0000005 访问违例。offscreen 下 QWidget 析构本就不完整
    # 清理手势（Qt 行为），稳定残留 12 个不增长，属 Qt 自身症状，非堆损坏元凶。
    try:
        for _o in list(app.findChildren(_QObject)):
            try:
                if _o.parent() is not None:
                    continue
            except Exception:  # noqa: BLE001
                pass
            try:
                _o.disconnect()
            except Exception:  # noqa: BLE001
                pass
            _o.deleteLater()
        for _ in range(2):
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
    except Exception:  # noqa: BLE001
        pass
    # 修复 qFatal(0xC0000409)：析构序列中（super().event → QWidget 析构 →
    # 1284 子 widget 析构）会产生**新**的 pending 事件（子对象 DeferredDelete /
    # LayoutRequest / Polish / Show 等）。这些事件在析构完成后仍留在队列，
    # 后续模块（如 m4_06 的 QThread 跨线程信号）processEvents 排空时访问
    # 已析构 C++ 对象 → use-after-free → qFatal(0xC0000409)。
    # event(DeferredDelete) 内的 removePostedEvents 只清空**析构前**的事件，
    # 清不掉析构中产生的新事件，故此处**析构完成后**再清空一次。
    try:
        from PyQt6.QtCore import QCoreApplication as _QCA2

        _QCA2.removePostedEvents(None, 0)
    except Exception:  # noqa: BLE001
        pass
    # 诊断：统计每次清理后的残留 widget 数量（qFatal 泄漏排查，写状态文件）
    try:
        import os as _os
        _stat = _os.environ.get("QV_LEAK_STAT_FILE")
        if _stat:
            from PyQt6.QtCore import QObject as _QObj
            try:
                from PyQt6.QtWidgets import QPanGesture as _PG
            except Exception:  # noqa: BLE001
                _PG = ()
            _nw = len(app.allWidgets())
            _ng = sum(1 for o in app.findChildren(_QObj)
                      if _PG and isinstance(o, _PG))
            _all = len(app.findChildren(_QObj))
            with open(_stat, "a", encoding="utf-8") as _f:
                _f.write(f"{_nw}|{_ng}|{_all}\n")
            # 诊断顽固残留：无 parent 或父对象已析构的孤儿 QObject 类名
            if os.environ.get("QV_LEAK_DEBUG") == "1":
                _orphan = []
                for _o in app.findChildren(_QObj):
                    try:
                        _p = _o.parent()
                        if _p is None or not _p:
                            _orphan.append(type(_o).__name__)
                    except Exception:  # noqa: BLE001
                        pass
                with open(_stat, "a", encoding="utf-8") as _f:
                    _f.write("ORPHAN|" + ",".join(_orphan) + "\n")
                # 诊断顽固残留：输出**所有**残留 QObject 的结构
                # （类名<父类名>），定位「parent 非 None 但仍存活的悬空对象」。
                # 这些对象被活着的父链持有（不在 topLevelWidgets 顶层），
                # 现有「仅 parent None」的孤儿清理抓不到 → 残留 6|12|17 稳定。
                _all = []
                for _o in app.findChildren(_QObj):
                    try:
                        _pn = ""
                        try:
                            _p = _o.parent()
                            if _p is not None:
                                _pn = type(_p).__name__
                        except Exception:  # noqa: BLE001
                            _pn = "<DEAD>"
                        _all.append(f"{type(_o).__name__}<{_pn}>")
                    except Exception:  # noqa: BLE001
                        _all.append("<DEAD>")
                with open(_stat, "a", encoding="utf-8") as _f:
                    _f.write("ALL|" + ",".join(_all) + "\n")
    except Exception:
        pass


@pytest.fixture(scope="module", autouse=True)
def _qt_module_teardown_cleanup():
    """每个模块结束后清空残留 pending 事件（阻断跨模块累积 qFatal）。

    修复 qFatal(0xC0000409)：module-scoped 窗口（如 test_m4_01/02 的 ``win``）
    在模块 teardown 时析构（约 1284 个子 widget）。析构序列中产生的新 pending
    事件（子对象 DeferredDelete / LayoutRequest / Polish / Show / MetaCall 等）
    在该窗口析构完成后仍留在全局事件队列，不被 function-scoped 的
    ``_qt_top_level_cleanup`` 捕获（它只清理本测试期间新增的顶层窗口）。
    后续模块（如 m4_06 的 QThread 跨线程信号）processEvents 排空时访问已析构
    C++ 对象 → use-after-free → qFatal(0xC0000409)。

    本 fixture 在**每个模块结束后**（含 module fixture teardown 之后）清空全部
    接收者、全部类型的 pending 事件，确保跨模块边界队列干净。
    """
    yield
    try:
        # 修复 qFatal(0xC0000409)：module-scoped 窗口（如 test_m4_01/02 的
        # ``win``）在模块 fixture teardown 中仅 deleteLater+sendPostedEvents，
        # 但 ``win`` 变量仍被 module 全局命名空间强引用（pytest 保留 module
        # globals 直至解释器退出），gc.collect() 不释放 → C++ 对象永不析构 →
        # 每模块残留数百 widget（516/609/1414…）线性累积 → Qt 堆损坏 →
        # qFatal(0xC0000409)。此处遍历所有已加载 module，删除其命名空间中
        # 的 QWidget 实例强引用，再 gc.collect + sendPostedEvents 强制析构，
        # 确保跨模块边界无 module 级窗口残留。
        import sys as _sys
        from PyQt6.QtWidgets import QWidget as _QWd
        from PyQt6.QtCore import QEvent as _QEv
        from PyQt6.QtCore import QCoreApplication as _QCA3

        for _mod in list(_sys.modules.values()):
            _md = getattr(_mod, "__dict__", None)
            if not _md:
                continue
            for _k in list(_md.keys()):
                try:
                    _v = _md[_k]
                    if isinstance(_v, _QWd):
                        _md[_k] = None
                except Exception:  # noqa: BLE001
                    continue
        import gc as _gc2
        _gc2.collect()
        _app = QApplication.instance()
        if _app is not None:
            # 修复 qFatal(0xC0000409)：模块结束后强制析构**所有顶层窗口**，
            # 包括被 pytest fixture 返回值缓存 / 闭包信号持有的 module-scoped
            # 窗口（这些窗口不在 sys.modules 顶层变量中，上面遍历捕获不到）。
            # 前置模块（如 test_ux_contracts / test_phase8_gui_ux 构造的
            # MainWindow）若残留顶层窗口，会与后续模块（m4_01 win）析构交互，
            # 留下孤儿 widget（残留 6 而非 2）→ m4_02 构造大页面时堆损坏 →
            # qFatal(0xC0000409)。此处断开信号 + close + deleteLater 强制析构，
            # 确保跨模块边界无顶层窗口残留。
            from PyQt6.QtCore import QObject as _QObjM
            for _tw in list(_app.topLevelWidgets()):
                try:
                    _td = getattr(_tw, "_teardown_signals", None)
                    if callable(_td):
                        _td()
                    try:
                        for _ch in _tw.findChildren(_QObjM):
                            try:
                                _ch.disconnect()
                            except Exception:  # noqa: BLE001
                                pass
                    except Exception:  # noqa: BLE001
                        pass
                    _tw.close()
                    _tw.deleteLater()
                except Exception:  # noqa: BLE001
                    pass
            for _ in range(3):
                _app.sendPostedEvents(None, _QEv.Type.DeferredDelete)
                _app.processEvents()
        _QCA3.removePostedEvents(None, 0)
        # 诊断：模块 teardown 完成后统计残留 widget（qFatal 排查，可选）
        try:
            import os as _os2
            _stat = _os2.environ.get("QV_LEAK_STAT_FILE")
            if _stat and _app is not None:
                from PyQt6.QtCore import QObject as _QObj2
                _nw = _app.allWidgets()
                _all = len(_app.findChildren(_QObj2))
                with open(_stat, "a", encoding="utf-8") as _f:
                    _f.write(f"MODULE_TEARDOWN|{_nw}|{_all}\n")
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


# --------------------------- 钩子 -----------------------------


def pytest_configure(config):
    """pytest 初始化钩子：记录关键路径便于排查。

    在 conftest 顶层已完成 sys.path / env 注入；这里仅打印一份配置快照到
    调试环境（``-s --debug-config`` 时可见）。正常 ``-q`` 模式下不产生输出。
    """
    config._qv_paths = {  # noqa: SLF001 - 内部诊断用
        "root": str(ROOT),
        "pytest_tmp": str(_pytest_tmp),
        "qt_platform": os.environ.get("QT_QPA_PLATFORM", "<default>"),
    }


def pytest_addoption(parser):
    """注册 --qv-summary 选项：结束时打印路径诊断快照。"""
    group = parser.getgroup("quantvortex")
    group.addoption(
        "--qv-summary",
        action="store_true",
        default=False,
        help="结束时打印 QuantVortex 测试环境诊断快照",
    )


def pytest_sessionfinish(session, exitstatus):
    """记录真实退出码（供 unconfigure 快退用）+ 打印诊断快照（可选）。"""
    # 第 10 期：pytest_unconfigure 的 Qt 快退需要真实退出码，先存档。
    session.config._qv_exit_code = int(exitstatus)  # noqa: SLF001
    if session.config.getoption("--qv-summary"):
        paths = getattr(session.config, "_qv_paths", None)
        if paths:
            print("\n" + "=" * 60)
            print("QuantVortex pytest environment:")
            for k, v in paths.items():
                print(f"  {k:>12}: {v}")
            print("=" * 60)
        del session.config._qv_summary_printed  # type: ignore[attr-defined]
    return None


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    """Qt 会话快退：绕过解释器 shutdown 与 Qt 静态析构（第 10 期根治）。

    根治 e2e 会话结束崩溃（0xC0000005 / Fatal Python error: Aborted）：
    faulthandler 取证显示崩溃线程 ``<no Python frame>``——发生在 pytest
    全部钩子执行完、junitxml 落盘、统计打印**之后**的 CPython finalization
    / Qt DLL 静态析构阶段。PyQt6 包装对象与 QCoreApplication 单例的析构
    顺序在 Windows 上不可控，残留顶层窗口 / QGestureManager 单例在析构
    序列中被访问 → abort。崩溃与测试结果无关（junit 完整），但污染进程
    退出码，导致验收误报 FAIL。

    本钩子 trylast 注册：其余插件（tmpdir 清理、cacheprovider 等）的
    unconfigure 全部执行完才轮到此处，随后 flush 输出并以真实退出码
    ``os._exit`` 终止进程，跳过必崩的 shutdown 阶段。

    安全条件（任一不满足则走正常退出，保持行为可回退）：
    - 非 pytest-xdist worker（worker 生命周期由主进程管理）；
    - 存在 QApplication 实例（纯逻辑会话无 Qt，正常退出）；
    - ``QV_NO_FAST_EXIT=1`` 可全局禁用（调试解释器 shutdown 问题时用）；
    - sessionfinish 已存档退出码。
    """
    if os.environ.get("QV_NO_FAST_EXIT") == "1":
        return
    if hasattr(config, "workerinput"):  # xdist worker 不干预
        return
    code = getattr(config, "_qv_exit_code", None)
    if code is None:
        return
    try:
        from PyQt6.QtWidgets import QApplication

        if QApplication.instance() is None:
            return
    except Exception:  # noqa: BLE001  # 无 PyQt6 环境走正常退出
        return
    # junitxml / 统计输出均已落盘；flush 后直接终止，跳过 Qt 静态析构。
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(code & 0xFF)  # noqa: SLF001 - 有意为之的快退（见 docstring）
