import sys
sys.path.insert(0, r"d:\PythonProject\QuantVortex")
from futures_quant.ui.design_system import status_color, font_size

result1 = status_color("danger", "dark")
result2 = font_size("dark", "font_body")
result3 = font_size("dark", "font_caption")

print(f'status_color(danger, dark): {result1}')
print(f'font_size(dark, font_body): {result2}')
print(f'font_size(dark, font_caption): {result3}')