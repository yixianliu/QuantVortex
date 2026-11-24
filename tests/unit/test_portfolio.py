"""Portfolio 投资组合单元测试。

覆盖：
    - process_trade：开仓、平仓、手续费、已实现盈亏、浮动盈亏；
    - equity / used_margin / available / risk_degree：资金指标计算；
    - update_price：逐日盯市价格更新；
    - summary：账户摘要输出。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from futures_quant.core.portfolio import Portfolio
from futures_quant.core.types import Direction, Offset, Trade


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def portfolio():
    """默认 Portfolio 实例。"""
    return Portfolio(
        initial_capital=1_000_000.0,
        margin_rate=0.10,
        commission_per_lot=3.0,
        multiplier=10.0,
    )


@pytest.fixture
def make_trade():
    """工厂：创建测试用 Trade。"""

    def _factory(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=1,
        price=4000.0,
        multiplier=10.0,
    ):
        return Trade(
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            price=price,
            multiplier=multiplier,
            datetime=datetime(2024, 1, 2, 10, 0, 0),
        )

    return _factory


# ---------------------------------------------------------------------------
# process_trade 测试
# ---------------------------------------------------------------------------

def test_open_long_position(portfolio, make_trade):
    """开多仓后应正确记录持仓与手续费。"""
    trade = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(trade)

    pos = portfolio.positions["rb2401"]
    assert pos.long_qty == 2
    assert pos.long_avg_price == 4000.0
    assert portfolio.realized_pnl == 0.0
    # 手续费：2手 × 3元/手 × 1.0 = 6元
    assert portfolio.total_commission == 6.0


def test_close_long_position_realizes_pnl(portfolio, make_trade):
    """平多仓应计算已实现盈亏并扣除手续费。"""
    # 先开 2 手 @4000
    t1 = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t1)
    # 再平 1 手 @4100（卖出平多），盈亏 = (4100-4000)×1×10 = 1000元
    t2 = make_trade(direction=Direction.SHORT, offset=Offset.CLOSE, quantity=1, price=4100.0)
    portfolio.process_trade(t2)

    pos = portfolio.positions["rb2401"]
    assert pos.long_qty == 1
    assert portfolio.realized_pnl == 1000.0
    # 手续费：开2手6元 + 平1手3元 = 9元
    assert portfolio.total_commission == 9.0


def test_open_short_position(portfolio, make_trade):
    """开空仓应正确记录持仓。"""
    trade = make_trade(direction=Direction.SHORT, offset=Offset.OPEN, quantity=3, price=4000.0)
    portfolio.process_trade(trade)

    pos = portfolio.positions["rb2401"]
    assert pos.short_qty == 3
    assert pos.short_avg_price == 4000.0


def test_close_short_position(portfolio, make_trade):
    """平空仓应计算已实现盈亏。"""
    t1 = make_trade(direction=Direction.SHORT, offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t1)
    # 平 1 手 @3900（买入平空），盈亏 = (4000-3900)×1×10 = 1000元
    t2 = make_trade(direction=Direction.LONG, offset=Offset.CLOSE, quantity=1, price=3900.0)
    portfolio.process_trade(t2)

    pos = portfolio.positions["rb2401"]
    assert pos.short_qty == 1
    assert portfolio.realized_pnl == 1000.0


# ---------------------------------------------------------------------------
# equity / used_margin / available / risk_degree 测试
# ---------------------------------------------------------------------------

def test_equity_initial(portfolio):
    """初始权益应等于初始资金。"""
    assert portfolio.equity() == 1_000_000.0


def test_used_margin_with_position(portfolio, make_trade):
    """持仓后占用保证金应按合约参数计算。"""
    t = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t)
    portfolio.update_price("rb2401", 4100.0)

    # 保证金 = 2手 × 4100元 × 10乘数 × 10% = 8200元
    used = portfolio.used_margin()
    assert used == 8200.0


def test_available_calculation(portfolio, make_trade):
    """可用资金 = 权益 - 占用保证金。"""
    t = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t)
    portfolio.update_price("rb2401", 4100.0)

    eq = portfolio.equity()
    used = portfolio.used_margin()
    avail = portfolio.available(equity=eq)
    assert avail == eq - used


def test_risk_degree(portfolio, make_trade):
    """风险度 = 占用保证金 / 权益。"""
    t = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t)
    portfolio.update_price("rb2401", 4100.0)

    eq = portfolio.equity()
    used = portfolio.used_margin()
    rd = portfolio.risk_degree(equity=eq)
    assert rd == used / eq


def test_risk_degree_equity_zero(portfolio):
    """权益 ≤ 0 时风险度应返回 999.0。"""
    assert portfolio.risk_degree(equity=0.0) == 999.0


def test_unrealized_pnl(portfolio, make_trade):
    """浮动盈亏应按标记价 vs 开仓均价计算。"""
    t = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t)
    portfolio.update_price("rb2401", 4100.0)

    # (4100-4000) × 2手 × 10乘数 = 2000元
    assert portfolio.unrealized_pnl() == 2000.0


# ---------------------------------------------------------------------------
# update_price 测试
# ---------------------------------------------------------------------------

def test_update_price_marks_to_market(portfolio):
    """update_price 应更新标记价。"""
    portfolio.update_price("rb2401", 4500.0)
    assert portfolio._current_prices["rb2401"] == 4500.0


# ---------------------------------------------------------------------------
# summary 测试
# ---------------------------------------------------------------------------

def test_summary_output(portfolio, make_trade):
    """summary 应返回包含关键指标的字典。"""
    t = make_trade(offset=Offset.OPEN, quantity=2, price=4000.0)
    portfolio.process_trade(t)
    portfolio.update_price("rb2401", 4100.0)

    s = portfolio.summary()
    assert "equity" in s
    assert "available" in s
    assert "used_margin" in s
    assert "realized_pnl" in s
    assert "unrealized_pnl" in s
    assert "total_commission" in s
    assert "risk_degree" in s
    assert isinstance(s["equity"], float)
    assert isinstance(s["risk_degree"], float)
