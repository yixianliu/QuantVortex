#!/usr/bin/env python3
import sys
sys.path.insert(0, r"d:\PythonProject\QuantVortex")

from futures_quant.ui.main_window import MainWindow, NAV_COLLAPSE_THRESHOLD, NAV_TAB_THRESHOLD, NAV_COLLAPSED_WIDTH

print("=== GUI尺寸适配验证 (UX-62) ===")
print(f"折叠阈值 (>=1100px 完整侧栏): {NAV_COLLAPSE_THRESHOLD}")
print(f"Tab切换阈值 (900-1100px 折叠为图标条): {NAV_TAB_THRESHOLD}")
print(f"折叠后宽度: {NAV_COLLAPSED_WIDTH}px")
print()

# 验证阈值正确性
assert NAV_COLLAPSE_THRESHOLD == 1100, f"折叠阈值应为 1100，实际 {NAV_COLLAPSE_THRESHOLD}"
assert NAV_TAB_THRESHOLD == 900, f"Tab阈值应为 900，实际 {NAV_TAB_THRESHOLD}"
assert NAV_COLLAPSED_WIDTH == 56, f"折叠宽度应为 56px，实际 {NAV_COLLAPSED_WIDTH}px"

print("✅ 所有阈值验证通过")
print("=== 验证模式说明 ===")
print("• 窗口宽度 >= 1100px：侧栏完整显示（文字 + 图标）")
print("• 窗口宽度 900-1100px：侧栏折叠为 56px 图标条")
print("• 窗口宽度 < 900px：隐藏侧栏，显示顶部 QTabWidget")
```