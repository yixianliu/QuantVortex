# -*- coding: utf-8 -*-
"""第 5 期排版优化：预测页副图 Tab 化冒烟测试（offscreen）。

覆盖：
    ① 副图页签（predict-sub-tab）存在、3 页、默认 MACD；
    ② 页签切换 currentWidget 正确，联动连接不丢；
    ③ 「叠加全部副图」开关往返 reparent 不崩；
    ④ 两档窗口尺寸（1200×800 / 1600×1200）下 minHeight 重算不崩、无异常；
    ⑤ chart.set_data 后 paintEvent 不崩（数据渲染正常）。

冒烟输出：SMOKE SUBTAB OK
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("QUANTVORTEX_NO_PERSIST", "1")

from PyQt6.QtCore import QPointF, QEvent
from PyQt6.QtGui import QMouseEvent, QPaintEvent
from PyQt6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])


def paint(widget):
    """直驱 paintEvent（offscreen 不保证真实绘制）。"""
    widget.paintEvent(QPaintEvent(widget.rect()))


# ---------- 构造预测页 ----------
from futures_quant.data.market_data import MarketDataManager
from futures_quant.storage.analysis_store import AnalysisStore
from futures_quant.ui.predict_ops_page import PredictOpsPage

tmp_db = os.path.join(
    tempfile.gettempdir() if os.name != "nt" else "D:/PythonProject/QuantVortex/.pytest_tmp",
    "predict_subtab_smoke.db",
)
mdm = MarketDataManager(source="synthetic")
store = AnalysisStore(tmp_db)
page = PredictOpsPage(mdm, store, None, None)
page.resize(1200, 800)
page.show()
app.processEvents()

# ① 副图页签结构
assert page.sub_tab.objectName() == "predict-sub-tab"
assert page.sub_tab.count() == 6, f"副图页签应含 6 页: {page.sub_tab.count()}"
assert page.sub_tab.currentWidget() is page.macd, "默认应显示 MACD"

# ② 页签切换 + 联动不丢（主图需先有数据，set_hover_fraction 才映射索引）
bars = [{"datetime": f"2026-01-{(i % 28) + 1:02d}", "open": 100 + i,
         "high": 105 + i, "low": 95 + i, "close": 102 + i, "volume": 1000 + i}
        for i in range(80)]
page.chart.set_data(bars)
app.processEvents()
page.sub_tab.setCurrentIndex(1)
app.processEvents()
assert page.sub_tab.currentWidget() is page.kdj, "切到 KDJ 页应显示 KDJ"
page.macd.hover_fraction.emit(0.4)
app.processEvents()
assert page.chart._hover != -1, "切换后 macd hover 仍应同步主图十字"
page.sub_tab.setCurrentIndex(2)
app.processEvents()
assert page.sub_tab.currentWidget() is page.rsi, "切到 RSI 页应显示 RSI"

# ③ 叠加开关往返
page._sub_stack_chk.setChecked(True)
app.processEvents()
assert page._sub_stack.isVisible() and not page.sub_tab.isVisible()
assert page.macd.parent() is page._sub_stack
page._sub_stack_chk.setChecked(False)
app.processEvents()
assert page.sub_tab.isVisible() and not page._sub_stack.isVisible()
assert page.sub_tab.currentWidget() is page.macd

# ④ 两档窗口尺寸 minHeight 重算不崩
from futures_quant.ui.responsive_layout import get_layout_manager

avail = max(480, int(get_layout_manager().height))
exp_sub = min(340, max(200, avail // 3))
exp_chart = min(420, max(280, avail // 2))
for w, h in ((1200, 800), (1600, 1200)):
    page.resize(w, h)
    app.processEvents()
    assert page.macd.minimumHeight() == exp_sub, f"{w}x{h} 副图高度异常"
    assert page.chart.minimumHeight() == exp_chart, f"{w}x{h} 主图高度异常"

# ⑤ 数据渲染：set_data 已在上方执行，此处直驱 paint 确认不崩
app.processEvents()
paint(page.chart)
paint(page.macd)
paint(page.kdj)
paint(page.rsi)

page.close()
store.close()
print("SMOKE SUBTAB OK")
