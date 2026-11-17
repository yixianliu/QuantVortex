import subprocess
import sys

result = subprocess.run(
    ["python", "scripts/acceptance.py"],
    cwd=r"d:\PythonProject\QuantVortex",
    capture_output=True,
    text=True,
    timeout=600
)
print("EXIT CODE:", result.returncode)
stdout = result.stdout[-8000:] if len(result.stdout) > 8000 else result.stdout
stderr = result.stderr[-3000:] if len(result.stderr) > 3000 else result.stderr
print("STDOUT:", stdout)
print("STDERR:", stderr)