"""Fix E501 issues in market_overview_page.py using precise line-based replacement."""
with open("futures_quant/ui/market_overview_page.py", "r", encoding="utf-8") as f:
    lines = f.readlines()

# Fix based on line numbers (0-indexed from flake8 output)
# Line 317 (index 316): info_card.setStyleSheet f-string
# Line 1493-1496: pnl_label.setText f-strings  
# Line 1539: pos_card.setStyleSheet
# Line 1546: pos_card.setStyleSheet (another one)
# Line 1552: pos_card.setStyleSheet (another one)
# Line 2092: HTML f-string
# Line 2100: HTML f-string
# Line 2227: HTML line
# Line 2687: h3 HTML line

# Let me check each line first
for lineno in [316, 1492, 1493, 1494, 1495, 1538, 1545, 1551, 2091, 2099, 2226, 2686]:
    if lineno < len(lines):
        print(f"Line {lineno+1} ({len(lines[lineno])} chars): {repr(lines[lineno][:120])}")
