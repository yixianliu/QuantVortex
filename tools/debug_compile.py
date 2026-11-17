import py_compile
import sys

try:
    py_compile.compile('futures_quant/ui/screening_page.py', doraise=True)
    print("Compile OK")
except py_compile.PyCompileError as e:
    print(f"Compile error: {e}")

# Also try compiling up to line 1363
with open('futures_quant/ui/screening_page.py', 'r') as f:
    lines = f.readlines()

source = ''.join(lines[:1363])
try:
    compile(source, 'test.py', 'exec')
    print("First 1363 lines compile OK")
except SyntaxError as e:
    print(f"Error at line {e.lineno}: {e.msg}")
    if e.text:
        print(f"  Text: {e.text.strip()}")
