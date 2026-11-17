with open('futures_quant/ui/screening_page.py', 'r') as f:
    lines = f.readlines()

# Try compiling lines 1-1362 (without html = ()
source = ''.join(lines[:1362])
try:
    compile(source, 'test.py', 'exec')
    print("Lines 1-1362 compile OK")
except SyntaxError as e:
    print(f"Error in lines 1-1362 at line {e.lineno}: {e.msg}")
    if e.text:
        print(f"  Text: {e.text.strip()}")

# Now try lines 1-1364 (with html = ( and first f-string)
source2 = ''.join(lines[:1364]) + '\n)'
try:
    compile(source2, 'test.py', 'exec')
    print("Lines 1-1364 + ) compile OK")
except SyntaxError as e:
    print(f"Error in lines 1-1364 at line {e.lineno}: {e.msg}")
    if e.text:
        print(f"  Text: {e.text.strip()}")
