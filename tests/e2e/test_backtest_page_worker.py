"""回测页面 Worker 异步流程集成测试（e2e）。

覆盖四种回测模式的完整 Worker 生命周期：
- 简单回测（simple）：service 返回结果 → _on_done → 更新 KPI / 图表 / 交易表 / 指标表
- 参数优化（opt）：_on_done → 更新 opt 表
- 敏感度分析（sens）：_on_done → 更新 sens 表
- 对比回测（compare）：_on_done → 更新 cmp 表 + 图表
- 异常流：Worker error → _on_err → 错误提示 + UI 恢复
- 中断流：_stop_run → requestInterruption → _on_interrupted → UI 恢复
- Worker 生命周期：_workers 列表的增删

所有测试在 QT_QPA_PLATFORM=offscreen 下运行，不依赖真实显示设备。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from futures_quant.data.market_data import MarketDataManager
from futures_quant.data.synthetic import SyntheticFeed
from futures_quant.ui.backtest_page import BacktestPage


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def mdm():
    """基于合成行情的 MarketDataManager 实例。"""
    return MarketDataManager(feed=SyntheticFeed(), source="synthetic")


@pytest.fixture
def page(qapp, mdm):
    """构建 BacktestPage 实例（header=False 避免 PageHeader 额外依赖）。"""
    pg = BacktestPage(mdm=mdm, store=None, config=None, session=None, header=False)
    yield pg
    pg.deleteLater()


# ============================================================================
# Mock service result builders
# ============================================================================

def _make_simple_result() -> dict:
    """构造简单回测的 service 返回值。"""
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
        "trades": [
            {"datetime": "2024-01-02 09:30", "symbol": "RB.SHFE", "side": "多", "price": 3500.0,
             "size": 1, "pnl": 500.0},
            {"datetime": "2024-01-03 10:00", "symbol": "RB.SHFE", "side": "空", "price": 3510.0,
             "size": 1, "pnl": -300.0},
        ],
        "sym": "RB.SHFE",
        "per": "D",
        "strat": "趋势跟踪",
        "report": None,
    }


def _make_opt_result() -> dict:
    """构造参数优化 service 返回值。"""
    return {
        "opt": True,
        "ranked": [
            {"params": {"fast": 5, "slow": 20}, "metrics": {"sharpe": 1.85, "total_return": 0.15, "max_drawdown": 0.08}},
            {"params": {"fast": 3, "slow": 10}, "metrics": {"sharpe": 1.20, "total_return": 0.08, "max_drawdown": 0.05}},
        ],
        "best_curve": [("2024-01-02", 1_150_000.0)],
        "default_curve": [("2024-01-02", 1_080_000.0)],
        "sym": "RB.SHFE",
        "per": "D",
        "best": {"params": {"fast": 5, "slow": 20}, "metrics": {"sharpe": 1.85, "total_return": 0.15}},
        "n_scanned": 2,
        "strat": "趋势跟踪",
    }


def _make_sens_result() -> dict:
    """构造敏感度分析 service 返回值。"""
    return {
        "sens": True,
        "grid": {("D", 500_000.0): {"total_return": 0.15, "sharpe": 1.45}},
        "caps": [250_000.0, 500_000.0, 1_000_000.0],
        "pers": ["5m", "15m", "30m", "1h", "D", "W"],
        "center_cap": 500_000.0,
        "center_curves": [("5m", [("2024-01-02", 500_000.0), ("2024-01-03", 510_000.0)])],
        "sym": "RB.SHFE",
        "strat": "趋势跟踪",
    }


def _make_compare_result() -> dict:
    """构造对比回测 service 返回值。"""
    return {
        "compare": True,
        "results": [
            {
                "strat": "趋势跟踪",
                "metrics": {"total_return": 0.15, "sharpe": 1.45, "max_drawdown": 0.08},
                "equity_curve": [("2024-01-02", 1_150_000.0)],
                "trades": [],
            },
            {
                "strat": "均值回归",
                "metrics": {"total_return": 0.08, "sharpe": 0.95, "max_drawdown": 0.05},
                "equity_curve": [("2024-01-02", 1_080_000.0)],
                "trades": [],
            },
        ],
        "sym": "RB.SHFE",
        "per": "D",
        "strat": "趋势跟踪",
        "primary": {
            "strat": "趋势跟踪",
            "metrics": {"total_return": 0.15, "sharpe": 1.45, "max_drawdown": 0.08},
            "equity_curve": [("2024-01-02", 1_150_000.0)],
            "trades": [],
        },
    }


# ============================================================================
# Test: _run 创建 Worker
# ============================================================================

def test_run_creates_worker_and_starts(page, mdm):
    """_run() 应创建 Worker 并加入 _workers，信号已连接。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_simple_result()
        mock_request.return_value = mock_svc

        page._run()

        assert len(page._workers) == 1
        worker = page._workers[0]
        assert worker is not None
        # 确认信号已连接（finished → _done → _on_done）
        assert worker.receivers(worker.finished) > 0

        # 清理：模拟 Worker 完成，避免残留线程
        result = worker._fn()
        page._done(worker, result, page._on_done)
        assert len(page._workers) == 0


def test_run_sets_mode_based_on_checkboxes(page, mdm):
    """_run() 根据复选框选择模式：simple/opt/sens/compare。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_simple_result()
        mock_request.return_value = mock_svc

        # 默认 simple
        page.opt_chk.setChecked(False)
        page.sens_chk.setChecked(False)
        page.cmp_chk.setChecked(False)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("mode") == "simple"
        page._done(worker, result, page._on_done)

        # opt
        page.opt_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("mode") == "opt"
        page._done(worker, result, page._on_done)

        # sens（opt 优先级更高，需先关 opt）
        page.opt_chk.setChecked(False)
        page.sens_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("mode") == "sens"
        page._done(worker, result, page._on_done)

        # compare（opt/sens 都关）
        page.sens_chk.setChecked(False)
        page.cmp_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("mode") == "compare"
        page._done(worker, result, page._on_done)


# ============================================================================
# Test: 简单回测成功流 → _on_done
# ============================================================================

def test_simple_backtest_on_done_updates_ui(page, mdm):
    """简单回测成功：service 返回结果 → _on_done 更新 KPI / 指标 / 交易表 / 状态。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_simple_result()
        mock_request.return_value = mock_svc

        page._run()
        worker = page._workers[0]
        result = worker._fn()

        # 通过 _done 驱动 _on_done，确保 worker 从 _workers 移除
        page._done(worker, result, page._on_done)

        # Worker 已从 _workers 移除
        assert len(page._workers) == 0

        # 状态信息已更新
        info_text = page.info.text()
        assert "完成" in info_text

        # 按钮已恢复：run 可用，stop 不可用
        assert page.run_btn.isEnabled()
        assert not page.stop_btn.isEnabled()

        # 骨架屏已隐藏
        assert page._skel is not None
        assert not page._skel.isVisible()

        # KPI 卡片已填充
        assert len(page._kpi_labels) > 0
        # 总收益率卡片应显示 15.00%
        total_return_label = page._kpi_labels.get("total_return")
        if total_return_label is not None:
            assert "15.00%" in total_return_label[1].text()

        # 交易表有 2 行
        assert page.trade_tbl.rowCount() == 2
        # 断言 dict 格式交易的单元格渲染正确（side→方向，size→数量，pnl→盈亏）
        assert page.trade_tbl.item(0, 0).text() == "2024-01-02 09:30"
        assert page.trade_tbl.item(0, 1).text() == "RB.SHFE"
        assert page.trade_tbl.item(0, 2).text() == "多"
        assert page.trade_tbl.item(0, 5).text() == "3500.00"
        assert page.trade_tbl.item(0, 7).text() == "500.00"
        assert page.trade_tbl.item(1, 2).text() == "空"
        assert page.trade_tbl.item(1, 7).text() == "-300.00"

        # 指标表有行
        assert page.metric_tbl.rowCount() > 0

        # 报告已生成，导出按钮可用
        assert page.export_btn.isEnabled()


# ============================================================================
# Test: 参数优化模式 → _on_done
# ============================================================================

def test_opt_mode_on_done_updates_opt_table(page):
    """参数优化结果应填充 opt_tbl 并标注最佳参数。"""
    result = _make_opt_result()
    page._on_done(result)

    assert page.opt_tbl.rowCount() == 2  # 2 个 ranked 条目
    # 最佳参数已缓存
    assert page._opt_best_params == {"fast": 5, "slow": 20}

    # 状态信息
    info_text = page.info.text()
    assert "参数优化完成" in info_text


# ============================================================================
# Test: 敏感度分析模式 → _on_done
# ============================================================================

def test_sens_mode_on_done_updates_sens_table(page):
    """敏感度分析结果应填充 sens_tbl 并记录中心资金/周期。"""
    result = _make_sens_result()
    page._on_done(result)

    assert page.sens_tbl.rowCount() > 0


# ============================================================================
# Test: 对比回测模式 → _on_done
# ============================================================================

def test_compare_mode_on_done_updates_cmp_table(page):
    """对比回测结果应填充 cmp_tbl 并叠加多条 equity_curve。"""
    result = _make_compare_result()
    page._on_done(result)

    assert page.cmp_tbl.rowCount() == 2  # 2 个策略
    assert page._compare_results is not None
    assert "趋势跟踪" in page._compare_results
    assert "均值回归" in page._compare_results

    # 状态信息
    info_text = page.info.text()
    assert "多策略对比完成" in info_text


# ============================================================================
# Test: 异常流 → _on_err
# ============================================================================

def test_on_err_shows_error_and_restores_ui(page):
    """Worker 抛异常 → _on_err 显示错误并恢复按钮状态。"""
    # 先模拟运行中状态
    page.run_btn.setEnabled(False)
    page.stop_btn.setEnabled(True)
    page._skel = page._skeleton_overlay(page, rows=6)
    page._skel.show()

    page._on_err("Backtester 运行失败：数据不足")

    # 错误信息已显示
    info_text = page.info.text()
    assert "回测失败" in info_text

    # 按钮已恢复
    assert page.run_btn.isEnabled()
    assert not page.stop_btn.isEnabled()

    # 骨架屏已隐藏
    assert not page._skel.isVisible()

    # Worker 已从 _workers 移除（_end_run 内部处理）
    assert len(page._workers) == 0


# ============================================================================
# Test: 中断流 → _on_interrupted
# ============================================================================

def test_on_interrupted_restores_ui(page):
    """协作式中断 → _on_interrupted 恢复 UI，不记为失败。"""
    page.run_btn.setEnabled(False)
    page.stop_btn.setEnabled(True)
    page._skel = page._skeleton_overlay(page, rows=6)
    page._skel.show()

    page._on_interrupted()

    # 中断信息已显示（不算失败）
    info_text = page.info.text()
    assert "回测已停止" in info_text

    # 按钮已恢复
    assert page.run_btn.isEnabled()
    assert not page.stop_btn.isEnabled()

    # 骨架屏已隐藏
    assert not page._skel.isVisible()

    # Worker 已从 _workers 移除
    assert len(page._workers) == 0


# ============================================================================
# Test: _stop_run 请求中断
# ============================================================================

def test_stop_run_requests_interruption(page, mdm):
    """_stop_run() 应调用当前 Worker 的 requestInterruption。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_simple_result()
        mock_request.return_value = mock_svc

        page._run()
        worker = page._workers[0]

        # 调用 _stop_run
        page._stop_run()

        # 中断标志应被设置
        assert worker.isInterruptionRequested()


# ============================================================================
# Test: _end_run 恢复 UI 状态
# ============================================================================

def test_end_run_restores_button_states(page):
    """_end_run() 应恢复 run/stop/export 按钮状态并隐藏骨架屏。"""
    page.run_btn.setEnabled(False)
    page.stop_btn.setEnabled(True)
    page.export_btn.setEnabled(False)
    page._skel = page._skeleton_overlay(page, rows=6)
    page._skel.show()
    page._report_path = "/fake/report.html"  # 有报告时导出按钮应可用

    page._end_run()

    assert page.run_btn.isEnabled()
    assert not page.stop_btn.isEnabled()
    assert page.export_btn.isEnabled()  # 有报告时导出按钮可用
    assert not page._skel.isVisible()


# ============================================================================
# Test: worker 生命周期
# ============================================================================

def test_worker_removed_after_completion(page, mdm):
    """Worker 完成后应从 _workers 移除（_done 内部逻辑）。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_simple_result()
        mock_request.return_value = mock_svc

        page._run()
        assert len(page._workers) == 1

        worker = page._workers[0]
        result = worker._fn()
        page._done(worker, result, page._on_done)

        assert len(page._workers) == 0


def test_worker_removed_after_error(page):
    """Worker 报错后应从 _workers 移除（_err 内部逻辑）。"""
    page._workers.append(MagicMock())
    assert len(page._workers) == 1

    worker = page._workers[0]
    page._err(worker, "测试错误", page._on_err)

    assert len(page._workers) == 0


def test_worker_removed_after_interruption(page):
    """Worker 中断后应从 _workers 移除（_interrupted 内部逻辑）。"""
    page._workers.append(MagicMock())
    assert len(page._workers) == 1

    worker = page._workers[0]
    page._interrupted(worker, page._on_interrupted)

    assert len(page._workers) == 0


# ============================================================================
# Test: 参数优化模式完整流程（集成）
# ============================================================================

def test_opt_integration_flow(page, mdm):
    """参数优化模式完整流：_run → work() → _on_done → UI 更新。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_opt_result()
        mock_request.return_value = mock_svc

        page.opt_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("opt") is True

        page._done(worker, result, page._on_done)

        assert len(page._workers) == 0
        # work() 内对参数网格取前 15 名（[:15]），故表格行数为 15
        assert page.opt_tbl.rowCount() == 15
        assert page.run_btn.isEnabled()
        assert not page.stop_btn.isEnabled()


# ============================================================================
# Test: 敏感度模式完整流程（集成）
# ============================================================================

def test_sens_integration_flow(page, mdm):
    """敏感度模式完整流：_run → work() → _on_done → UI 更新。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_sens_result()
        mock_request.return_value = mock_svc

        page.opt_chk.setChecked(False)
        page.sens_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("sens") is True

        page._done(worker, result, page._on_done)

        assert len(page._workers) == 0
        assert page.sens_tbl.rowCount() > 0
        assert page.run_btn.isEnabled()


# ============================================================================
# Test: 对比模式完整流程（集成）
# ============================================================================

def test_compare_integration_flow(page, mdm):
    """对比模式完整流：_run → work() → _on_done → UI 更新。"""
    with patch("futures_quant.app.service_locator.request") as mock_request:
        mock_svc = MagicMock()
        mock_svc.run_backtest.return_value = _make_compare_result()
        mock_request.return_value = mock_svc

        page.opt_chk.setChecked(False)
        page.sens_chk.setChecked(False)
        page.cmp_chk.setChecked(True)
        page._run()
        worker = page._workers[0]
        result = worker._fn()
        assert result.get("compare") is True

        page._done(worker, result, page._on_done)

        assert len(page._workers) == 0
        # work() 内遍历全部策略（STRATEGIES 共 8 个），故表格行数为 8
        assert page.cmp_tbl.rowCount() == 8
        assert page.run_btn.isEnabled()


# ============================================================================
# Test: 回测服务不可用时的回退（Backtester 直连路径）
# ============================================================================

def test_backtester_fallback_when_service_unavailable(page, mdm):
    """service_locator.request 抛异常时，应回退到 Backtester 直连路径。"""
    with patch("futures_quant.app.service_locator.request", side_effect=KeyError("backtest_service")):
        with patch("futures_quant.backtest.backtester.Backtester") as mock_bt:
            mock_instance = MagicMock()
            mock_instance.run.return_value = {
                "metrics": {"total_return": 0.10, "sharpe": 1.10},
                "equity_curve": [("2024-01-02", 1_100_000.0)],
                "trades": [],
            }
            mock_bt.return_value = mock_instance

            page._run()
            worker = page._workers[0]
            result = worker._fn()

            # 回退路径也能产出结果
            assert result is not None
            assert "metrics" in result

            page._done(worker, result, page._on_done)
            assert len(page._workers) == 0
