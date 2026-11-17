"""Replace tabs with 4 spaces in QSS template section of design_system.py."""
with open("futures_quant/ui/design_system.py", "r", encoding="utf-8") as f:
    lines = f.readlines()

start = None
end = None
for i, line in enumerate(lines):
    if "_QSS_TEMPLATE = " in line and '"""' in line:
        start = i
    if start is not None and line.strip() == '"""':
        end = i
        break

print(f"QSS template: lines {start+1} to {end+1}")

for i in range(start, end + 1):
    lines[i] = lines[i].replace("\t", "    ")

with open("futures_quant/ui/design_system.py", "w", encoding="utf-8") as f:
    f.writelines(lines)

print("Done replacing tabs with spaces in QSS template")
