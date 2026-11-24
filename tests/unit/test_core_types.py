# -*- coding: utf-8 -*-
"""core/types.py 单元测试。

覆盖：Direction / Offset / OrderType / OrderStatus 枚举，
Bar / Order / Trade / Position 数据类及 Position.update_on_trade。
"""

from __future__ import annotations

from datetime import datetime

from futures_quant.core.types import (
    Bar,
    Direction,
    Offset,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Trade,
)


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------
def test_direction_values():
    assert Direction.LONG == "LONG"
    assert Direction.SHORT == "SHORT"
    assert Direction.NET == "NET"


def test_direction_is_str_enum():
    assert isinstance(Direction.LONG, str)


# ---------------------------------------------------------------------------
# Offset
# ---------------------------------------------------------------------------
def test_offset_values():
    assert Offset.OPEN == "OPEN"
    assert Offset.CLOSE == "CLOSE"
    assert Offset.CLOSE_TODAY == "CLOSE_TODAY"
    assert Offset.CLOSE_YESTERDAY == "CLOSE_YESTERDAY"


# ---------------------------------------------------------------------------
# OrderType
# ---------------------------------------------------------------------------
def test_ordertype_values():
    assert OrderType.MARKET == "MARKET"
    assert OrderType.LIMIT == "LIMIT"


# ---------------------------------------------------------------------------
# OrderStatus
# ---------------------------------------------------------------------------
def test_orderstatus_values():
    assert OrderStatus.SUBMITTED == "SUBMITTED"
    assert OrderStatus.FILLED == "FILLED"
    assert OrderStatus.PARTIAL == "PARTIAL"
    assert OrderStatus.CANCELLED == "CANCELLED"
    assert OrderStatus.REJECTED == "REJECTED"


# ---------------------------------------------------------------------------
# Bar
# ---------------------------------------------------------------------------
def test_bar_defaults():
    now = datetime(2024, 1, 1, 9, 0, 0)
    bar = Bar(symbol="rb2410.SHFE", datetime=now, open=3500.0, high=3510.0,
              low=3490.0, close=3505.0, volume=100.0, open_interest=5000.0)
    assert bar.symbol == "rb2410.SHFE"
    assert bar.datetime == now
    assert bar.open == 3500.0
    assert bar.high == 3510.0
    assert bar.low == 3490.0
    assert bar.close == 3505.0
    assert bar.volume == 100.0
    assert bar.open_interest == 5000.0
    assert bar.settle is None
    assert bar.prev_settle is None


def bar_with_settle() -> Bar:
    return Bar(
        symbol="rb2410.SHFE", datetime=datetime(2024, 1, 1, 9, 0, 0),
        open=3500.0, high=3510.0, low=3490.0, close=3505.0,
        volume=100.0, open_interest=5000.0,
        settle=3500.0, prev_settle=3495.0,
    )


def test_bar_settle_fields():
    bar = bar_with_settle()
    assert bar.settle == 3500.0
    assert bar.prev_settle == 3495.0


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------
def test_order_defaults():
    order = Order(
        symbol="rb2410.SHFE", direction=Direction.LONG, offset=Offset.OPEN,
        quantity=1,
    )
    assert order.order_type == OrderType.MARKET
    assert order.limit_price is None
    assert order.status == OrderStatus.SUBMITTED
    assert order.datetime is None
    assert order.filled_price is None
    assert order.filled_quantity == 0
    assert order.reject_reason == ""
    assert order.order_id == ""
    assert order.bars_alive == 0


def test_order_limit():
    order = Order(
        symbol="rb2410.SHFE", direction=Direction.SHORT, offset=Offset.CLOSE,
        quantity=2, order_type=OrderType.LIMIT, limit_price=3600.0,
    )
    assert order.order_type == OrderType.LIMIT
    assert order.limit_price == 3600.0


# ---------------------------------------------------------------------------
# Trade
# ---------------------------------------------------------------------------
def test_trade_defaults():
    trade = Trade(
        symbol="rb2410.SHFE", direction=Direction.LONG, offset=Offset.OPEN,
        quantity=1, price=3500.0, datetime=datetime(2024, 1, 1, 9, 0, 0),
    )
    assert trade.commission == 0.0
    assert trade.order_id == ""
    assert trade.pnl == 0.0
    assert trade.multiplier == 10.0


def test_trade_with_pnl():
    trade = Trade(
        symbol="rb2410.SHFE", direction=Direction.LONG, offset=Offset.CLOSE,
        quantity=1, price=3600.0, datetime=datetime(2024, 1, 1, 10, 0, 0),
        commission=5.0, order_id="ord123", pnl=100.0, multiplier=10.0,
    )
    assert trade.pnl == 100.0
    assert trade.commission == 5.0
    assert trade.multiplier == 10.0


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------
def test_position_net_qty():
    pos = Position(symbol="rb2410.SHFE", long_qty=5, short_qty=2,
                   long_avg_price=3500.0, short_avg_price=3400.0)
    assert pos.net_qty == 3


def test_position_net_qty_empty():
    pos = Position(symbol="rb2410.SHFE")
    assert pos.net_qty == 0


def test_position_open_long():
    """开多：持仓增加，均价加权。"""
    pos = Position(symbol="rb2410.SHFE")
    realized = pos.update_on_trade(Direction.LONG, Offset.OPEN, 2, 3500.0, multiplier=10.0)
    assert realized == 0.0
    assert pos.long_qty == 2
    assert pos.long_avg_price == 3500.0
    assert pos.net_qty == 2


def test_position_open_long_again():
    """再次开多：均价加权平均。"""
    pos = Position(symbol="rb2410.SHFE", long_qty=2, long_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.LONG, Offset.OPEN, 3, 3600.0, multiplier=10.0)
    assert realized == 0.0
    assert pos.long_qty == 5
    assert abs(pos.long_avg_price - 3560.0) < 1e-9


def test_position_close_long():
    """平多：用 SHORT+CLOSE 减少多头，产生已实现盈亏。"""
    pos = Position(symbol="rb2410.SHFE", long_qty=5, long_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.SHORT, Offset.CLOSE, 2, 3600.0, multiplier=10.0)
    assert abs(realized - (3600.0 - 3500.0) * 2 * 10.0) < 1e-9
    assert pos.long_qty == 3
    assert abs(pos.long_avg_price - 3500.0) < 1e-9


def test_position_close_long_full():
    """全部平多：持仓清零，均价重置。"""
    pos = Position(symbol="rb2410.SHFE", long_qty=2, long_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.SHORT, Offset.CLOSE, 2, 3600.0, multiplier=10.0)
    assert abs(realized - (3600.0 - 3500.0) * 2 * 10.0) < 1e-9
    assert pos.long_qty == 0
    assert pos.long_avg_price == 0.0


def test_position_open_short():
    """开空：持仓增加，均价加权。"""
    pos = Position(symbol="rb2410.SHFE")
    realized = pos.update_on_trade(Direction.SHORT, Offset.OPEN, 2, 3500.0, multiplier=10.0)
    assert realized == 0.0
    assert pos.short_qty == 2
    assert pos.short_avg_price == 3500.0


def test_position_close_short():
    """平空：用 LONG+CLOSE 减少空头，产生已实现盈亏。"""
    pos = Position(symbol="rb2410.SHFE", short_qty=5, short_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.LONG, Offset.CLOSE, 2, 3400.0, multiplier=10.0)
    assert abs(realized - (3500.0 - 3400.0) * 2 * 10.0) < 1e-9
    assert pos.short_qty == 3


def test_position_close_short_full():
    """全部平空：持仓清零。"""
    pos = Position(symbol="rb2410.SHFE", short_qty=2, short_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.LONG, Offset.CLOSE, 2, 3400.0, multiplier=10.0)
    assert abs(realized - (3500.0 - 3400.0) * 2 * 10.0) < 1e-9
    assert pos.short_qty == 0
    assert pos.short_avg_price == 0.0


def test_position_close_exceeds():
    """平仓数量超过持仓，只平仓现有数量。"""
    pos = Position(symbol="rb2410.SHFE", long_qty=2, long_avg_price=3500.0)
    realized = pos.update_on_trade(Direction.SHORT, Offset.CLOSE, 5, 3600.0, multiplier=10.0)
    assert abs(realized - (3600.0 - 3500.0) * 2 * 10.0) < 1e-9
    assert pos.long_qty == 0
