path = r"d:\PythonProject\QuantVortex\futures_quant\ai\news_feed.py"
with open(path, "r", encoding="utf-8") as f:
    lines = f.readlines()
flagged = [452, 453, 565, 911, 921, 1076, 1127, 1130, 1136, 1138, 1195, 1196, 1197, 1198, 1199, 1329, 1775, 2101, 2162, 2517, 807, 2325, 2344, 2345, 2346, 2347, 2348, 2349, 2350, 2351, 2357, 1894, 1662, 1666, 1755]
for n in flagged:
    if 0 < n <= len(lines):
        print(f"{n}: {lines[n-1]!r}")
