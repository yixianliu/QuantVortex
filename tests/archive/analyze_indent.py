import tokenize
path = r"d:\PythonProject\QuantVortex\test_indent.py"
with open(path, "r") as f:
    tokens = list(tokenize.generate_tokens(f.readline))
lines = open(path).readlines()
brackets = "([{)]"
flagged = (5, 8, 11, 14, 17, 21, 25, 29, 30, 31, 32, 33, 37, 41, 45, 47)
for i, line in enumerate(lines, 1):
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    bcols = [(t.string, t.start[1]) for t in tokens
             if t.start[0] == i and t.type == tokenize.OP and t.string in brackets]
    marker = " <-- FLAGGED" if i in flagged else ""
    print(f"L{i:02d} indent={indent} brackets={bcols}{marker}  {stripped[:30]!r}")
