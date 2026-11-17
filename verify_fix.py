import sys
sys.path.insert(0, r"d:\PythonProject\QuantVortex")
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication
app = QApplication([])

from futures_quant.ui.main_window import MainWindow
mw = MainWindow()

# Test 1: push_status_log with plain text
mw._push_status_log("\u6d4b\u8bd5\u6dcf\u6d5c")
print(f"Test 1 - text: '\u6d4b\u8bd5\u6dcf\u6d5c', actual: '{mw._status_log.text()}', expected: '\u6d4b\u8bd5\u6dcf\u6d5c', pass: {mw._status_log.text() == '\u6d4b\u8bd5\u6dcf\u6d5c'}")

# Test 2: push_status_log with warning emoji
mw._push_status_log("\u26a0\ufe0f \u8b1f\u56e0\u6d8b\u8bd9")
print(f"Test 2 - warning emoji present: {'\u26a0\ufe0f' in mw._status_log.text()}")

# Test 3: push_status_log with down emoji
mw._push_status_log("\U0001f449 \u4e0b\u884c\u6d4b\u8bd-handler")
print(f"Test 3 - down emoji present: {'\U0001f449' in mw._status_log.text()}")

# Test 4: push_status_log with up emoji
mw._push_status_log("\U0001f44a \u4e0a\u884c\u6d4b\u8bd-test")
print(f"Test 4 - up emoji present: {'\U0001f44a' in mw._status_log.text()}")

# Test 5: timer timeout clears text
mw._push_status_log("\u9633\u666e\u6d87\u6d25\u60c5")
mw._status_log_timer.timeout.emit()
print(f"Test 5 - after timeout, text: '{mw._status_log.text()}', expected: '', pass: {mw._status_log.text() == ''}")

mw.close()