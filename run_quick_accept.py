#!/usr/bin/env python3
import subprocess
import sys

result = subprocess.run(
    [sys.executable, "scripts/acceptance.py", "--quick"],
    cwd=r"d:\PythonProject\QuantVortex",
    capture_output=True,
    text=True,
    timeout=600
)
print("EXIT CODE:", result.returncode)
print("STDOUT:", result.stdout[-5000:] if len(result.stdout) > 5000 else result.stdout)
print("STDERR:", result.stderr[-2000:] if len(result.stderr) > 2000 else result.stderr)