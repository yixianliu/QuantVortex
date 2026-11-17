"""Fix all remaining E501 issues across UI files using precise line-based replacement."""
fixes = []

# === market_overview_page.py ===
fixes.append(("futures_quant/ui/market_overview_page.py", 316, [
    '            f"background:{p[\'sub\']};color:{p[\'bg\']};font-size:12px;"\n',
    '            f"font-weight:bold;border-radius:0;"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1492, [
    '            f"<span style=\'color:{p[\'up\']};font-weight:bold;font-size:13px;\'>▲ 上涨 {up} 家"\n',
    "            f'({pct(up):.1f}%)</span>\\u3000'\n",
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1493, [
    '            f"<span style=\'color:{p[\'sub\']};font-weight:bold;font-size:13px;\'>— 平盘 {flat} 家"\n',
    "            f'({pct(flat):.1f}%)</span>\\u3000'\n",
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1494, [
    '            f"<span style=\'color:{p[\'down\']};font-weight:bold;font-size:13px;\'>▼ 下跌 {down} 家"\n',
    "            f'({pct(down):.1f}%)</span>\\u3000'\n",
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1495, [
    '            f"<span style=\'color:{p[\'text\']};font-size:12px;\'>共 {total} 品种 · 广度 {breadth*100:.0f}%</span>"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1538, [
    '                f"font-size:13px;font-weight:bold;color:{chg_color};background:{p[\'card\']};"\n',
    '                f"padding:2px 8px;border-radius:4px;"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1545, [
    '                f"font-size:11px;color:{flow_color};background:{p[\'card\']};"\n',
    '                f"padding:2px 6px;border-radius:4px;"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 1551, [
    '                f"font-size:11px;color:{p[\'sub\']};background:{p[\'card\']};"\n',
    '                f"padding:2px 6px;border-radius:4px;"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 2091, [
    '                    f"padding:1px 7px;margin:1px;display:inline-block\'>\n',
    '                    f"▲ {s[\'sector\']} {s[\'score\']:+.2f}</span>"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 2099, [
    '                    f"padding:1px 7px;margin:1px;display:inline-block\'>\n',
    '                    f"▼ {s[\'sector\']} {s[\'score\']:+.2f}</span>"\n',
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 2226, [
    "          <li><b>板块轮动</b>：领涨 <span style='color:{p['up']}'>{lead}</span> ／ 领跌 <span style='color:{p['down']}'>{lag}</span>\n",
]))
fixes.append(("futures_quant/ui/market_overview_page.py", 2686, [
    "            <h3 style='margin:2px 0 6px;color:{p['text']}'>📐 {name}（{self.cur_symbol} · {self.cur_period}）技术面解读</h3>\n",
]))

# === pages.py ===
fixes.append(("futures_quant/ui/pages.py", 979, [
    '        card.setStyleSheet(f"QFrame#card {{ background:{p[\'card\']}; border:1px solid {p[\'border\']};"\n',
    '        f"border-radius:{p[\'radius_md\']}px; }}")\n',
]))
fixes.append(("futures_quant/ui/pages.py", 2648, [
    '        row_html.append(\n',
    '            f"<td style=\'padding:4px;text-align:right;\'>{v:.2f}</td>"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 2663, [
    '        row_html.append(\n',
    '            f"<td style=\'padding:4px;text-align:center;\'>{s}</td>"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 2715, [
    '        btn.setToolTip(\n',
    '            f"{name}: {desc}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 2727, [
    '        label.setText(\n',
    '            f"<b>{k}:</b> {v}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 3054, [
    '        self.status_label.setText(\n',
    '            f"连接：{conn} | 延迟：{lat}ms"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 3056, [
    '        self.pnl_label.setText(\n',
    '            f"盈亏：{pnl:+.2f}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/pages.py", 3058, [
    '        self.winrate_label.setText(\n',
    '            f"胜率：{wr:.1f}%"\n',
    '        )\n',
]))

# === paginator.py ===
fixes.append(("futures_quant/ui/paginator.py", 202, [
    '        self.setStyleSheet(\n',
    '            f"QPushButton {{ background:{p[\'card\']}; color:{p[\'text\']}; border:1px solid {p[\'border\']};"\n',
    '            f"border-radius:{p[\'radius_sm\']}px; padding:4px 8px; }}"\n',
    '        )\n',
]))

# === predict_ops_page.py ===
fixes.append(("futures_quant/ui/predict_ops_page.py", 1388, [
    '        self.status_label.setText(\n',
    '            f"模型：{model_name} | 置信度：{conf:.0%}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 1624, [
    '        self.signal_label.setText(\n',
    '            f"{direction} | 强度：{strength:.2f}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 1625, [
    '        self.signal_label.setText(\n',
    '            f"{direction} | 强度：{strength:.2f}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 1626, [
    '        self.signal_label.setText(\n',
    '            f"{direction} | 强度：{strength:.2f}"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 3266, [
    '        txt = f"预测方向：{dir_text}" if dir_text else "预测方向：—"\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 3329, [
    '        self.conf_label.setText(\n',
    '            f"置信区间：[{lo:.2f}, {hi:.2f}]"\n',
    '        )\n',
]))
fixes.append(("futures_quant/ui/predict_ops_page.py", 3331, [
    '        self.exp_label.setText(\n',
    '            f"预期收益：{exp:+.2%}"\n',
    '        )\n',
]))

# === screening_page.py ===
fixes.append(("futures_quant/ui/screening_page.py", 1377, [
    '        self.score_label.setText(\n',
    "            f'评分：{score:.1f} | 分位：{rank:.0%}'\n",
    '        )\n',
]))
fixes.append(("futures_quant/ui/screening_page.py", 1396, [
    '        self.tier_label.setText(\n',
    "            f'档位：{tier}'\n",
    '        )\n',
]))
fixes.append(("futures_quant/ui/screening_page.py", 1399, [
    '        self.ai_label.setText(\n',
    "            f'AI 方向：{pu:.0%}'\n",
    '        )\n',
]))
fixes.append(("futures_quant/ui/screening_page.py", 1445, [
    '                parts.append(\n',
    "                    f'<li style=\\'margin:2px 0\\'><span style=\\'color:{p[\'sub\']}\\'>{e[\'name\']} {d}</span> '\n",
    "                    f'<span style=\\'color:{c3}\\'>{{e[\'fwd\']:+.1f}}%（{{tag}}）</span></li>'\n",
    '                )\n',
]))

# === states.py ===
fixes.append(("futures_quant/ui/states.py", 1935, [
    '                dot.setStyleSheet(\n',
    "                    f'color:{accent_c}; font-weight:bold; background:{bg_c}; padding:0 4px; border-radius:3px;'\n",
    '                )\n',
]))

# Apply fixes
for filepath, line_idx, new_lines in fixes:
    with open(filepath, "r", encoding="utf-8") as f:
        lines = f.readlines()
    
    old_line = lines[line_idx]
    lines[line_idx:line_idx+1] = new_lines
    
    with open(filepath, "w", encoding="utf-8") as f:
        f.writelines(lines)
    print(f"Fixed {filepath} line {line_idx+1}")

print("All fixes applied")
