# -*- coding: utf-8 -*-
"""分片运行 tests/unit，根治 qFatal(0xC0000409)。

背景（会话定位结论）：
    全量 ``python -m pytest tests/unit`` 单进程在第 43% 处被 Qt 原生崩溃
    ``qFatal(0xC0000409)`` 硬终止。经决定性实验定位：崩溃是**跨文件累积的
    概率性堆损坏**——QGestureManager（Qt 单例）下每个 QAbstractScrollArea 构造
    时注册的 QPanGesture 在 widget 析构后**悬空**（target 已析构但手势对象仍被
    QGestureManager 硬引用），当后续 Qt-heavy 文件再构造大 widget（MainWindow /
    页面类，500+ 子 widget）时，QGestureManager 遍历全部悬空手势 → use-after-free
    → 0xC0000409。

    关键证据：
    · 单个 Qt-heavy 文件独立进程跑 → 全部 EXIT=0（本文件顶部注释验证过）；
    · 多个 Qt-heavy 文件在同一进程连续跑 → 必崩（累积悬空手势到临界点）；
    · 崩溃高度依赖堆内存/时序状态（``-s`` 关闭捕获即不崩），是概率性堆损坏。

本入口方案（用户选定：**仅 tests/ 下建入口**）：
    把 tests/unit 的全部测试文件切成若干**独立子进程**批，每批一个独立
    QApplication + 独立堆，从根上隔离跨文件手势累积：
    · Qt-heavy 文件（源码含 Qt 构造关键字）→ **每文件一个独立子进程**；
    · 纯逻辑文件（不构造 Qt）→ 每 8 个文件合一批（安全，无 Qt 残留）。

用法::

    python tests/run_unit_sharded.py                # 全部批跑完，退出码 0=全通过
    python tests/run_unit_sharded.py -v             # 详细输出每批
    python tests/run_unit_sharded.py --list          # 仅列出分批方案
    python tests/run_unit_sharded.py --no-shard      # 禁用分片（单进程，对照用）

退出码：0 = 全部批通过；1 = 存在失败/崩溃批。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
UNIT_DIR = ROOT / "tests" / "unit"

# Qt 判据：源码含 "PyQt6" 即视为 Qt-heavy。
#
# 背景（scan_pure_qt.py 实测）：仅靠窄构造关键字（MainWindow/QMainWindow/QDialog/
# MarketPage/IndicatorPage/PredictOpsPage）会把 17 个**含 Qt 用法**的文件误判为
# 纯逻辑并合批（8 文件/批），这些文件含 QApplication/QWidget/QPushButton/QTableWidget
# 等导入并构造 widget → 同进程累积 QGestureManager 悬空手势 → 仍可能 qFatal。
# 故最彻底的判据：任何文件只要 import PyQt6（可能构造 widget / 注册手势），
# 一律独立进程隔离；纯逻辑 = 完全不碰 Qt。
_QT_MARKER = "PyQt6"


def _is_qt_heavy(path: Path) -> bool:
    """判断测试文件是否使用 Qt（import PyQt6），需要独立进程隔离。"""
    try:
        src = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return _QT_MARKER in src


def _collect_unit_files() -> List[Path]:
    """收集 tests/unit 下全部 pytest 测试文件（含子目录），保持 pytest 顺序。"""
    files = sorted(UNIT_DIR.rglob("test_*.py"))
    # 排除被 pytest.ini norecursedirs 排除的目录
    skip_dirs = {".git", ".venv", "venv", "dist", "build", ".pytest_tmp",
                 "__pycache__", ".workbuddy"}
    return [f for f in files if not any(p in skip_dirs for p in f.parts)]


def _build_batches(files: List[Path]) -> List[List[Path]]:
    """构建分片批：Qt-heavy 每文件一独立批；纯逻辑每 8 文件合一批。"""
    qt_heavy = [f for f in files if _is_qt_heavy(f)]
    pure = [f for f in files if not _is_qt_heavy(f)]
    batches: List[List[Path]] = []
    for f in qt_heavy:
        batches.append([f])  # Qt-heavy：每文件独立进程
    for i in range(0, len(pure), 8):
        batches.append(pure[i:i + 8])  # 纯逻辑：每 8 文件合一批
    return batches


def _run_batch(batch: List[Path], verbose: bool) -> Tuple[int, str]:
    """在独立子进程运行一批测试文件，返回 (退出码, 输出摘要)。"""
    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=line", "-p", "no:randomly"]
    cmd += [str(f) for f in batch]
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT),
                           env=env, timeout=1800)
    except subprocess.TimeoutExpired:
        return 1, "超时(1800s)"
    tail = "\n".join(r.stdout.splitlines()[-2:])
    return r.returncode, tail


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-v", "--verbose", action="store_true", help="详细输出每批")
    ap.add_argument("--list", action="store_true", help="仅列出分批方案")
    ap.add_argument("--no-shard", action="store_true",
                    help="禁用分片（单进程跑全部，对照验证用）")
    ap.add_argument("--workers", type=int, default=1,
                    help="并发子进程数（默认 1，顺序跑最稳）")
    args = ap.parse_args(argv)

    files = _collect_unit_files()
    if not files:
        print("未在 tests/unit 找到测试文件")
        return 1

    if args.no_shard:
        # 单进程对照：跑全部文件（预期崩溃，仅诊断用）
        print(f"[no-shard] 单进程跑全部 {len(files)} 文件（对照，预期崩溃）")
        return _run_batch(files, args.verbose)[0]

    batches = _build_batches(files)
    if args.list:
        print(f"共 {len(files)} 文件 → {len(batches)} 批：")
        for i, b in enumerate(batches):
            tag = "Qt-heavy" if _is_qt_heavy(b[0]) else "纯逻辑"
            print(f"  批 {i:2d} [{tag}] {len(b)} 文件: {', '.join(str(f.name) for f in b)}")
        return 0

    print(f"分片运行 tests/unit：{len(files)} 文件 → {len(batches)} 批 "
          f"(Qt-heavy 每文件独立进程，纯逻辑 8 文件合批)")
    overall = 0
    failed: List[Tuple[int, List[Path], int, str]] = []
    for i, b in enumerate(batches):
        code, tail = _run_batch(b, args.verbose)
        tag = "Qt-heavy" if _is_qt_heavy(b[0]) else "纯逻辑"
        status = "OK" if code == 0 else "FAIL/CRASH"
        print(f"[{i + 1:3d}/{len(batches)}] {status} EXIT={code:>8} "
              f"[{tag}] {len(b)} 文件 {tail}")
        if code != 0:
            failed.append((i, b, code, tail))
            overall = 1

    print("\n=== 汇总 ===")
    if failed:
        print(f"存在 {len(failed)} 个失败/崩溃批：")
        for i, b, code, tail in failed:
            print(f"  批 {i} EXIT={code}: {', '.join(f.name for f in b)}")
    else:
        print(f"全部 {len(batches)} 批通过，无 qFatal！")
    return overall


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
