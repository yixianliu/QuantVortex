with open('futures_quant/ui/screening_page.py', 'rb') as f:
    data = f.read()

cr_count = data.count(b'\r')
crlf_count = data.count(b'\r\n')
lf_count = data.count(b'\n')
print(f'CR (\\r): {cr_count}')
print(f'CRLF (\\r\\n): {crlf_count}')
print(f'LF (\\n): {lf_count}')
print(f'CR without LF: {cr_count - crlf_count}')
print(f'LF without CR: {lf_count - crlf_count}')
print(f'Starts with BOM: {data[:3] == b"\\xef\\xbb\\xbf"}')
print(f'First 20 bytes: {data[:20]}')

# Check if there are any tabs
tab_count = data.count(b'\t')
print(f'Tab characters: {tab_count}')
