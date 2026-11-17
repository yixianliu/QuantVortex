# 将 new_html_block.txt 的内容插入 backtester.py 替换 lines 531-569
with open('futures_quant/backtest/backtester.py', 'r', encoding='utf-8') as f:
    lines = f.readlines()

with open('new_html_block.txt', 'r', encoding='utf-8') as f:
    new_block_lines = f.readlines()

# 确保新块每行都以换行符结尾
new_block_lines = [line if line.endswith('\n') else line + '\n' for line in new_block_lines]

# 替换 lines[530:569] (0-indexed, 对应 1-indexed line 531-569)
new_lines = lines[:530] + new_block_lines + lines[569:]

with open('futures_quant/backtest/backtester.py', 'w', encoding='utf-8') as f:
    f.writelines(new_lines)

print('替换完成')
