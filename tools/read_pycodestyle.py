src = open(r"D:\anaconda3\Lib\site-packages\pycodestyle.py").read()
idx = src.find("def _check_indent")
print(src[idx:idx+5000])
