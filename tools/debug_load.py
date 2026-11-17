#!/usr/bin/env python3
import sys
sys.path.insert(0, r"D:\PythonProject\QuantVortex")

# Read and parse the file
with open(r"D:\PythonProject\QuantVortex\futures_quant\strategy\auto_evolve.py", "r", encoding="utf-8") as f:
    content = f.read()

# Find load_profitable function
import re
match = re.search(r'def load_profitable\([^)]*\):', content)
if match:
    # Print the function signature area
    start = match.start()
    # Find the end of the function (next def at same indentation or end)
    lines = content[start:start+500].split('\n')
    print("load_profitable function signature area:")
    for i, line in enumerate(lines[:30], 1):
        print(f"{i}: {line}")