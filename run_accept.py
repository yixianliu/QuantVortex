import subprocess
import sys

result = subprocess.run(
    ["python", "scripts/acceptance.py", "--quick"],
    cwd=r"d:\PythonProject\QuantVortex",
    capture_output=True,
    text=True,
    timeout=600
)
print("EXIT CODE:", result.returncode)
stdout = result.stdout[-5000:] if len(result.stdout) > 5000 else result.stdout
stderr = result.stderr[-2000:] if len(result.stderr) > 2000 else result.stderr
print("STDOUT:", stdout)
print("STDERR:", stderr)