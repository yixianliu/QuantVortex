"""独立回测页（SimpleBacktestPage）集成测试。

覆盖：
- 页面构建：PAGE_KEY、合约/周期/策略下拉框、默认日期、默认资金；
- 策略参数面板动态生成与切换；
- Worker 结果渲染：KPI 卡、资金曲线图、成交明细表（dict 与对象两种 trade 格式）；
- 导出/去预测按钮状态；
- 主题切换；
- 取消回测：requestInterruption → UI 恢复；
- 异常流：Worker 错误 → on_err 回调 → UI 恢复。

所有测试在 QT_QPA_PLATFORM=offscreen 下运行，不依赖真实显示设备。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from futures_quant.data.market_data import MarketDataManager
from futures_quant.data.synthetic import SyntheticFeed
from futures_quant.ui.simple_backtest_page import (
    SimpleBacktestPage,
    STRATEGIES,
)


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def mdm():
    """基于合成行情的 MarketDataManager 实例。"""
    return MarketDataManager(feed=SyntheticFeed(), source="synthetic")


@pytest.fixture
def page(qapp, mdm):
    """构建 SimpleBacktestPage 实例。"""
    pg = SimpleBacktestPage(mdm=mdm, store=None, config=None, session=None)
    yield pg
    pg.deleteLater()


# ============================================================================
# Mock service result builders
# ============================================================================

def _make_simple_result(with_dict_trades: bool = False) -> dict:
    """构造简单回测的 service 返回值。

    参数:
        with_dict_trades: 为 True 时 trades 为 dict 列表（Mock/service 常见格式）；
            为 False 时为对象列表（Backtester 直连格式）。
    """
    trades = [
        {"datetime": "2024-01-02 09:30", "symbol": "RB.SHFE", "direction": "多",
         "quantity": 1, "pnl": 500.0},
        {"datetime": "2024-01-03 10:00", "symbol": "RB.SHFE", "direction": "空",
         "quantity": 1, "pnl": -300.0},
    ]
    if not with_dict_trades:
        # 对象形式：用 MagicMock 模拟具有 .direction/.pnl 等属性的 trade 对象
        trades = [
            MagicMock(
                datetime="2024-01-02 09:30",
                symbol="RB.SHFE",
                direction=MagicMock(value="多"),
                quantity=1,
                pnl=500.0,
            ),
            MagicMock(
                datetime="2024-01-03 10:00",
                symbol="RB.SHFE",
                direction=MagicMock(value="空"),
                quantity=1,
                pnl=-300.0,
            ),
        ]
    return {
        "metrics": {
            "start_equity": 1_000_000.0,
            "end_equity": 1_150_000.0,
            "total_return": 0.15,
            "annual_return": 0.12,
            "sharpe": 1.45,
            "max_drawdown": 0.08,
            "win_rate": 0.62,
            "profit_factor": 1.35,
        },
        "equity_curve": [
            ("2024-01-02", 1_000_000.0),
            ("2024-01-03", 1_010_000.0),
            ("2024-01-04", 1_150_000.0),
        ],
        "trades": trades,
        "sym": "RB.SHFE",
        "per": "D",
        "strat": "趋势跟踪",
        "report": None,
    }


# ============================================================================
# 测试：页面构建
# ============================================================================

def test_page_key_and_combos(page):
    """页面标识与下拉框默认内容正确。"""
    assert page.PAGE_KEY == "simple_backtest"
    assert page.sym_cb.count() > 0
    assert page.per_cb.count() > 0
    assert page.strat_cb.count() == len(STRATEGIES)
    # 默认资金 100 万
    assert abs(page.capital_spin.value() - 1_000_000) < 1e-6
    # 起始日期 < 结束日期，校验提示应隐藏
    assert page.start_edit.date() < page.end_edit.date()
    assert page._validation_hint.isHidden()


def test_strategy_param_panel_changes(page):
    """切换策略后，参数面板应重新生成对应参数控件。"""
    # 先默认策略（趋势跟踪）：fast/slow/atr_period/stop_mult/lots
    page.strat_cb.setCurrentIndex(0)
    page._on_strat_change(0)
    param_keys = set(page._param_widgets.keys())
    assert "fast" in param_keys
    assert "slow" in param_keys
    assert "atr_period" in param_keys

    # 切换到网格策略：grid_step/grid_count/lots_per_grid
    page.strat_cb.setCurrentIndex(2)  # Grid
    page._on_strat_change(2)
    param_keys = set(page._param_widgets.keys())
    assert "grid_step" in param_keys
    assert "grid_count" in param_keys
    assert "lots_per_grid" in param_keys
    assert "fast" not in param_keys


# ============================================================================
# 测试：Worker 结果渲染（dict trade 格式 —— 修复 #dict-trade-access 缺陷）
# ============================================================================

def test_simple_backtest_on_done_renders_dict_trades(qapp, page):
    """_render_result 应能正确渲染 dict 格式的 trades（修复 #dict-trade-access 缺陷）。"""
    result = _make_simple_result(with_dict_trades=True)
    page._render_result(result)

    # KPI 卡更新（StatCard 数值存在内部 QLabel _val 中）
    assert page.kpis["总收益"]._val.text() == "+15.00%"
    assert page.kpis["夏普比率"]._val.text() == "1.45"
    assert page.kpis["最大回撤"]._val.text() == "8.00%"

    # 成交表：2 笔交易
    assert page.trade_tbl.rowCount() == 2
    # 第一笔：多单，pnl 500.00
    assert page.trade_tbl.item(0, 0).text() == "2024-01-02 09:30"
    assert page.trade_tbl.item(0, 1).text() == "多"
    assert page.trade_tbl.item(0, 2).text() == "1"
    assert page.trade_tbl.item(0, 3).text() == "500.00"
    # 第二笔：空单，pnl -300.00
    assert page.trade_tbl.item(1, 0).text() == "2024-01-03 10:00"
    assert page.trade_tbl.item(1, 1).text() == "空"
    assert page.trade_tbl.item(1, 2).text() == "1"
    assert page.trade_tbl.item(1, 3).text() == "-300.00"

    # 导出按钮应启用
    assert page.export_btn.isEnabled()


def test_simple_backtest_on_done_renders_object_trades(qapp, page):
    """_render_result 也应能正确渲染对象格式的 trades（Backtester 直连）。"""
    result = _make_simple_result(with_dict_trades=False)
    page._render_result(result)

    assert page.trade_tbl.rowCount() == 2
    assert page.trade_tbl.item(0, 0).text() == "2024-01-02 09:30"
    assert page.trade_tbl.item(0, 1).text() == "多"
    assert page.trade_tbl.item(0, 3).text() == "500.00"


# ============================================================================
# 测试：主题切换
# ============================================================================

def test_theme_switch_refreshes_kpi(page):
    """切换主题后 KPI 卡颜色应刷新，数值保持不变。"""
    result = _make_simple_result(with_dict_trades=True)
    page._render_result(result)
    total_before = page.kpis["总收益"]._val.text()

    page.set_theme("light")
    assert page.kpis["总收益"]._val.text() == total_before

    page.set_theme("dark")
    assert page.kpis["总收益"]._val.text() == total_before


# ============================================================================
# 测试：取消回测
# ============================================================================

def test_cancel_requests_interruption(page):
    """点击取消时应请求 Worker 中断。"""
    mock_worker = MagicMock()
    page._bt_worker = mock_worker
    page._running = True
    page.run_btn.setEnabled(False)
    page.cancel_btn.setEnabled(True)

    page._cancel_backtest()

    mock_worker.requestInterruption.assert_called_once()


# ============================================================================
# 测试：异常流（Worker error → on_err 回调 → UI 恢复）
# ============================================================================

def test_worker_error_restores_ui(page):
    """Worker 异常时，运行按钮应恢复可用，取消按钮应禁用，显示错误提示。"""
    page._running = False
    page.run_btn.setEnabled(False)
    page.cancel_btn.setEnabled(True)

    # 模拟 _run_worker 的 on_err 回调被调用
    captured = {}

    def fake_run_worker(fn, on_done=None, on_err=None, on_interrupted=None):
        captured["on_err"] = on_err
        captured["on_done"] = on_done
        captured["on_interrupted"] = on_interrupted
        return MagicMock()

    with patch.object(page, "_run_worker", side_effect=fake_run_worker):
        page._run_backtest()

    assert "on_err" in captured, "_run_worker 未被调用（on_err 未捕获）"

    # 触发错误回调
    captured["on_err"]("数据源连接失败")

    assert page.run_btn.isEnabled()
    assert not page.cancel_btn.isEnabled()
    assert page._running is False


# ============================================================================
# 测试：export / goto_predict 按钮
# ============================================================================

def test_export_btn_disabled_before_result(page):
    """未运行回测前，导出按钮应处于禁用状态。"""
    assert not page.export_btn.isEnabled()


def test_goto_predict_btn_disabled_before_result(page):
    """未运行回测前，去预测按钮应处于禁用状态。"""
    assert not page.goto_predict_btn.isEnabled()
