import tokenize
path = r"d:\PythonProject\QuantVortex\futures_quant\ai\news_feed.py"
with open(path, "r") as f:
    tokens = list(tokenize.generate_tokens(f.readline))
lines = open(path).readlines()
brackets = "([{)]"
# lines of interest: flagged + siblings
interest = set([452, 453, 565, 911, 921, 1076, 1127, 1130, 1136, 1138, 1195, 1196, 1197, 1198, 1199, 1329, 1775, 2101, 2162, 2517])
# add siblings: previous line and next few lines for each flagged
for n in list(interest):
    interest.add(n - 1)
    interest.add(n + 1)
    interest.add(n + 2)
interest = sorted(n for n in interest if 0 < n <= len(lines))
for i in interest:
    line = lines[i - 1]
    stripped = line.lstrip(" ")
    indent = len(line) - len(stripped)
    bcols = [(t.string, t.start[1]) for t in tokens
             if t.start[0] == i and t.type == tokenize.OP and t.string in brackets]
    print(f"L{i:04d} indent={indent} brackets={bcols}  {stripped[:60]!r}")
