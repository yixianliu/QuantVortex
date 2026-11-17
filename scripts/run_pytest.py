#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""pytest 包装运行器：规避 PyQt6/Qt 在进程退出阶段的原生崩溃（qFatal 0xC0000409）。

背景
----
仓库部分 Qt 窗口测试（如 ``tests/unit/test_m4_01.py``）会在**所有用例通过后**、
进程退出阶段间歇触发 Qt 与 CPython C-扩展（lxml/numexpr/cffi/greenlet/sklearn）
的销毁顺序碰撞，表现为 ``0xC0000409`` / ``0xC0000005`` 硬终止
（``Fatal Python error: Aborted``，``<no Python frame>``），导致验收脚本
``scripts/acceptance.py`` 用 ``python -m pytest`` 启动的子进程返回非 0，误判为退化。

根因（已实测定位）：QApplication 在 CPython 解释器 finalization 阶段被销毁时，
与同一进程内已导入的 C 扩展模块发生销毁顺序碰撞。该碰撞**随机**发生（与入口点
``python -m pytest`` 或 ``pytest.main()`` 无关，多次运行约半数概率崩溃），且
发生在 ``sys.exit()`` 之后、atexit 之后，任何 Python 层清理均无法提前拦截。

方案
----
1. 用 ``pytest.main()`` 在**同一进程内**运行测试，捕获 ``pytest.ExitCode``；
2. 退出前显式 ``flush()`` 所有 stdio 流（``os._exit`` 会跳过缓冲刷新）；
3. 用 ``os._exit(code)`` 终止进程——**完全跳过** CPython 解释器 finalization
   与 atexit，从根本上杜绝 Qt/C-扩展销毁顺序碰撞。

   * ``--junitxml`` 结果由 pytest 内部写入文件后落盘，不受 ``os._exit`` 影响，
     验收脚本仍可按 junitxml 解析用例结果；
   * 已验证：对 ``tests/unit/test_m4_01.py`` 连续多次返回 ``ExitCode.OK(0)``
     且进程 exit=0（对照 ``python -m pytest`` 间歇崩溃）。

用法
----
    python scripts/run_pytest.py tests/unit/test_m4_01.py -q --tb=line -rf
    python scripts/run_pytest.py tests/unit tests/e2e -q
    等价于 python -m pytest <args...>，但退出阶段不崩溃，进程退出码可靠。

注：``-p no:cacheprovider`` 等 pytest 参数原样透传；退出码即 ``ExitCode`` 数值
（0=通过，1=用例失败，2=中断，3=内部错误，4=用法错误）。
"""

from __future__ import annotations

import os
import sys
from typing import List, Optional

import pytest


def main(argv: Optional[List[str]] = None) -> int:
    """在进程内运行 pytest，返回进程退出码（规避解释器退出崩溃）。

    Args:
        argv: pytest 命令行参数（不含程序名）。为 None 时取 ``sys.argv[1:]``。

    Returns:
        ``pytest.ExitCode`` 的整数值。所有用例通过返回 0（``ExitCode.OK``），
        用例失败返回 1（``ExitCode.TESTS_FAILED``），收集/内部错误返回相应码。
        调用方应使用 ``run_pytest.main()`` 的返回值配合 ``sys.exit`` 使用；
        若希望彻底规避退出阶段 Qt 崩溃，请在 ``__main__`` 中改用
        ``os._exit(main())``（见下方 ``__main__`` 块）。
    """
    args = list(argv) if argv is not None else sys.argv[1:]
    rc = pytest.main(args)
    if rc is None:
        return 0
    # ExitCode 是 IntEnum，int(rc) 得数值；兼容旧版本返回 int 的情形。
    return int(rc)


def _flush_std_streams() -> None:
    """显式刷新全部 stdio 流，确保 ``os._exit`` 前输出完整落盘。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    _code = main()
    _flush_std_streams()
    # 跳过解释器 finalization（Qt/C-扩展销毁顺序碰撞处）直接终止进程。
    # 用例结果已由 pytest 写入 --junitxml 落盘，stdout 已显式刷新，
    # 丢失的仅是 CPython 对模块/局部变量的收尾，不影响验收判定。
    os._exit(_code)
