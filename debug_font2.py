import sys
sys.path.insert(0, r"d:\PythonProject\QuantVortex")
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from futures_quant.ui.design_system import build_qss

qss = build_qss("dark")
# Find all font-size patterns
import re
sizes = re.findall(r'font-size:(\d+)px', qss)
print(f"All font-sizes in original QSS: {sizes}")
print(f"Unique font-sizes: {set(sizes)}")
print(f"'font-size:12px;' present: {'font-size:12px;' in qss}")
print(f"'font-size:13px;' present: {'font-size:13px;' in qss}")