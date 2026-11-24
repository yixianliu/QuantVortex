"""RiskManager 风控模块单元测试。

覆盖：
    - check_order：单笔下单前资金、仓位、交易时段、可用资金校验；
    - on_new_bar：回撤、保证金风险度、单日亏损、权益归零检查；
    - halt / reset：异常风控暂停与手动恢复；
    - start：初始化账户基准。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from futures_quant.config.settings import RiskConfig
from futures_quant.core.types import Direction, Offset, Order
from futures_quant.risk.risk_manager import RiskManager


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def risk_cfg() -> RiskConfig:
    """默认风控配置。"""
    return RiskConfig(
        max_order_qty=100,
        max_position_per_symbol=50,
        max_drawdown=0.20,
        max_daily_loss=5000.0,
        margin_halt_ratio=0.95,
        margin_warn_ratio=0.80,
        non_trading_hours_block=True,
    )


@pytest.fixture
def mock_portfolio():
    """模拟 Portfolio 对象。"""
    p = MagicMock()
    p.equity.return_value = 1_000_000.0
    p.used_margin.return_value = 100_000.0
    p.risk_degree.return_value = 0.10
    p._current_prices = {}
    p.positions = {}
    p.margin_rate = 0.10
    return p


@pytest.fixture
def mock_contract():
    """模拟合约对象。"""
    c = MagicMock()
    c.symbol = "rb2401"
    c.margin_rate = 0.10
    c.multiplier = 10.0
    c.trading_hours = [["09:00", "15:00"]]
    c.delivery_date = None
    return c


@pytest.fixture
def make_order():
    """工厂：创建测试用 Order。"""

    def _factory(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=1,
        limit_price=None,
        dt=None,
    ):
        return Order(
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            limit_price=limit_price,
            datetime=dt if dt is not None else datetime(2024, 1, 2, 10, 0, 0),
            order_id="O000001",
        )

    return _factory


# ---------------------------------------------------------------------------
# check_order 测试
# ---------------------------------------------------------------------------

def test_check_order_pass(risk_cfg, mock_portfolio, mock_contract, make_order):
    """正常订单应通过所有风控检查。"""
    rm = RiskManager(risk_cfg)
    order = make_order(quantity=10)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is True
    assert reason == ""


def test_check_order_halted_blocks_open(risk_cfg, mock_portfolio, mock_contract, make_order):
    """风控已暂停时，开仓单应被拒绝。"""
    rm = RiskManager(risk_cfg)
    rm.halt("测试触发")
    order = make_order(offset=Offset.OPEN)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is False
    assert "暂停开仓" in reason


def test_check_order_halted_allows_close(risk_cfg, mock_portfolio, mock_contract, make_order):
    """风控已暂停时，平仓单应允许通过。"""
    rm = RiskManager(risk_cfg)
    rm.halt("测试触发")
    order = make_order(offset=Offset.CLOSE)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is True
    assert reason == ""


def test_check_order_invalid_quantity(risk_cfg, mock_portfolio, mock_contract, make_order):
    """数量为 0 或负数应被拒绝。"""
    rm = RiskManager(risk_cfg)
    order = make_order(quantity=0)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is False
    assert "非法" in reason


def test_check_order_qty_exceeds_limit(risk_cfg, mock_portfolio, mock_contract, make_order):
    """单笔数量超过上限应被拒绝。"""
    rm = RiskManager(risk_cfg)
    order = make_order(quantity=999)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is False
    assert "超过上限" in reason


def test_check_order_position_limit(risk_cfg, mock_portfolio, mock_contract, make_order):
    """单品种持仓超过上限应被拒绝。"""
    rm = RiskManager(risk_cfg)
    pos = MagicMock()
    pos.long_qty = 45
    pos.short_qty = 0
    mock_portfolio.positions = {"rb2401": pos}
    order = make_order(quantity=10)  # 45 + 10 = 55 > 50
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is False
    assert "持仓超过上限" in reason


def test_check_order_insufficient_funds(risk_cfg, mock_portfolio, mock_contract, make_order):
    """可用资金不足应被拒绝（或先命中总仓位占用比例超限，两者皆表示拒单）。"""
    rm = RiskManager(risk_cfg)
    # equity 100万，used_margin 100万，可用资金为 0，任何开仓都会不足
    mock_portfolio.equity.return_value = 100_000.0
    mock_portfolio.used_margin.return_value = 100_000.0
    order = make_order(quantity=1, limit_price=5000.0)
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract)
    assert ok is False
    # 总仓位占用检查在可用资金检查之前，两者皆表示资金不足拒单
    assert "可用资金不足" in reason or "总仓位占用比例超限" in reason


# ---------------------------------------------------------------------------
# on_new_bar 测试
# ---------------------------------------------------------------------------

def test_on_new_bar_drawdown_halt(risk_cfg, mock_portfolio, mock_contract):
    """总回撤超过阈值应触发 halt。"""
    rm = RiskManager(risk_cfg)
    rm.start(mock_portfolio)
    mock_portfolio.equity.return_value = 700_000.0  # 回撤 30% > 20%
    triggered = rm.on_new_bar(mock_portfolio, datetime(2024, 1, 2, 10, 0, 0))
    assert rm.halted is True
    assert "max_drawdown" in triggered
    assert rm.halt_reason == "总回撤超限"


def test_on_new_bar_margin_halt(risk_cfg, mock_portfolio, mock_contract):
    """保证金风险度超过强平线应触发 halt。"""
    rm = RiskManager(risk_cfg)
    mock_portfolio.risk_degree.return_value = 0.98  # > 0.95
    triggered = rm.on_new_bar(mock_portfolio, datetime(2024, 1, 2, 10, 0, 0))
    assert rm.halted is True
    assert "margin_halt" in triggered


def test_on_new_bar_margin_warn(risk_cfg, mock_portfolio, mock_contract):
    """保证金风险度在预警线与强平线之间应仅预警不 halt。"""
    rm = RiskManager(risk_cfg)
    mock_portfolio.risk_degree.return_value = 0.85  # 0.80 ~ 0.95
    triggered = rm.on_new_bar(mock_portfolio, datetime(2024, 1, 2, 10, 0, 0))
    assert rm.halted is False
    assert "margin_warn" in triggered


def test_on_new_bar_equity_zero(risk_cfg, mock_portfolio, mock_contract):
    """权益 ≤ 0 应直接 halt。"""
    rm = RiskManager(risk_cfg)
    mock_portfolio.equity.return_value = 0.0
    triggered = rm.on_new_bar(mock_portfolio, datetime(2024, 1, 2, 10, 0, 0))
    assert rm.halted is True
    assert "equity_zero" in triggered


def test_on_new_bar_daily_loss(risk_cfg, mock_portfolio, mock_contract):
    """单日亏损超过阈值应触发 halt。"""
    rm = RiskManager(risk_cfg)
    rm.start(mock_portfolio)  # daily_start_equity = 1,000,000
    rm.day = datetime(2024, 1, 2).date()  # 设为当天，避免 on_new_bar 重置 daily_start_equity
    mock_portfolio.equity.return_value = 990_000.0  # 亏损 10000 > 5000
    triggered = rm.on_new_bar(mock_portfolio, datetime(2024, 1, 2, 10, 0, 0))
    assert rm.halted is True
    assert "max_daily_loss" in triggered


# ---------------------------------------------------------------------------
# halt / reset / start 测试
# ---------------------------------------------------------------------------

def test_halt_and_reset(risk_cfg, mock_portfolio):
    """halt 后 reset 应能恢复交易。"""
    rm = RiskManager(risk_cfg)
    rm.halt("人工触发")
    assert rm.halted is True
    assert rm.halt_reason == "人工触发"
    rm.reset()
    assert rm.halted is False
    assert rm.halt_reason == ""


def test_start_initializes_equity(risk_cfg, mock_portfolio):
    """start 应记录初始权益作为基准。"""
    rm = RiskManager(risk_cfg)
    mock_portfolio.equity.return_value = 1_000_000.0
    rm.start(mock_portfolio)
    assert rm.max_equity == 1_000_000.0
    assert rm.daily_start_equity == 1_000_000.0


# ---------------------------------------------------------------------------
# 非交易时段（带具体时钟的日内 bar）测试
# ---------------------------------------------------------------------------

def test_check_order_non_trading_hours(risk_cfg, mock_portfolio, mock_contract, make_order):
    """非交易时段下单应被拒绝（日内 bar，非 00:00）。"""
    rm = RiskManager(risk_cfg)
    order = make_order(dt=datetime(2024, 1, 2, 22, 0, 0))  # 夜盘外
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract, order.datetime)
    assert ok is False
    assert "非交易时段" in reason


def test_check_order_trading_hours_ok(risk_cfg, mock_portfolio, mock_contract, make_order):
    """交易时段下单应通过。"""
    rm = RiskManager(risk_cfg)
    order = make_order(dt=datetime(2024, 1, 2, 10, 0, 0))
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract, order.datetime)
    assert ok is True


def test_check_order_daily_bar_skips_time_check(
    risk_cfg, mock_portfolio, mock_contract, make_order
):
    """日线（00:00 时间戳）应跳过交易时段检查。"""
    rm = RiskManager(risk_cfg)
    order = make_order(dt=datetime(2024, 1, 2, 0, 0, 0))
    ok, reason = rm.check_order(order, mock_portfolio, mock_contract, order.datetime)
    assert ok is True
