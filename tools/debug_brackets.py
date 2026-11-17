with open('futures_quant/ui/screening_page.py', 'r') as f:
    lines = f.readlines()

# Count brackets/parens/braces up to line 1363 (0-indexed: 1362)
parens = 0
brackets = 0
braces = 0
in_string = False
string_char = None
escape = False

for i, line in enumerate(lines[:1363], 1):
    for ch in line:
        if escape:
            escape = False
            continue
        if ch == '\\':
            escape = True
            continue
        if in_string:
            if ch == string_char:
                in_string = False
            continue
        if ch in ('"', "'"):
            in_string = True
            string_char = ch
            continue
        if ch == '(':
            parens += 1
        elif ch == ')':
            parens -= 1
        elif ch == '[':
            brackets += 1
        elif ch == ']':
            brackets -= 1
        elif ch == '{':
            braces += 1
        elif ch == '}':
            braces -= 1

print(f"After line 1363: parens={parens}, brackets={brackets}, braces={braces}")
