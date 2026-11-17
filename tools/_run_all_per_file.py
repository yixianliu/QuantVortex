"""逐文件独立进程运行 tests/unit，规避 PyQt6 offscreen 累积型栈损坏。

崩溃特征（0xC0000409）：仅当 >290 个用例在同一进程累积时偶发，
逐文件隔离可给出确定性绿/红结论。
"""
from __future__ import annotations

import os
import subprocess
import sys
import glob

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["QUANTVORTEX_NO_PERSIST"] = "1"

ROOT = os.path.dirname(os.path.abspath(__file__))
files = sorted(glob.glob(os.path.join(ROOT, "tests", "unit", "**", "test_*.py"), recursive=True))

passed_files = 0
failed_files = []
total_pass = 0
total_fail = 0
errors = []

for f in files:
    rel = os.path.relpath(f, ROOT)
    # 跳过已知崩溃文件，单独处理
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pytest", rel, "-q", "-p", "no:cacheprovider"],
            capture_output=True,
            text=True,
            timeout=300,
            cwd=ROOT,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired:
        errors.append((rel, "TIMEOUT"))
        continue
    out = r.stdout + r.stderr
    # 解析最后一行 "N passed, M failed"
    last = out.strip().splitlines()
    summary = ""
    for ln in reversed(last):
        if "passed" in ln or "failed" in ln:
            summary = ln.strip()
            break
    if r.returncode == 0:
        passed_files += 1
        total_pass += 1
    else:
        # 崩溃(负退出码) 或 断言失败
        failed_files.append((rel, r.returncode, summary))
        total_fail += 1

print("=" * 60)
print(f"FILES: {passed_files} PASS / {total_fail} FAIL / {len(errors)} TIMEOUT")
print(f"TOTAL FILES: {len(files)}")
if failed_files:
    print("\n--- FAILED FILES ---")
    for rel, rc, summary in failed_files:
        print(f"  {rel}: rc={rc} {summary}")
if errors:
    print("\n--- TIMEOUT FILES ---")
    for rel, _ in errors:
        print(f"  {rel}")
