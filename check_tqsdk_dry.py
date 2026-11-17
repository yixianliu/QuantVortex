import subprocess
import sys

result = subprocess.run(
    [sys.executable, '-m', 'pip', 'install', '--dry-run', 'tqsdk'],
    capture_output=True, text=True, timeout=60
)
print("=" * 60)
print("TqSdk pip dry-run 结果")
print("=" * 60)
print("Exit code:", result.returncode)
print("STDOUT:", result.stdout[-1000:] if len(result.stdout) > 1000 else result.stdout)
print("STDERR:", result.stderr[-500:] if len(result.stderr) > 500 else result.stderr)
print("=" * 60)

# 分析输出
if result.returncode == 0:
    print("✅ pip干运行成功：tqsdk 可安装且不破坏环境")
else:
    print("⚠️ pip干运行受限：可能需要独立 venv")
    # 检查输出中是否有关键信息
    if "tqsdk" in result.stdout.lower():
        print("✅ 输出中包含 tqsdk 相关信息")
    if "not found" in result.stdout.lower() or "No matching distribution" in result.stdout.lower():
        print("⚠️ tqsdk 在当前环境中不可直接安装")
    if "already satisfied" in result.stdout.lower():
        print("✅ tqsdk 已安装在当前环境中")