"""PaperBroker 仿真经纪商单元测试。

覆盖：
    - fill_now：有效价格即时成交，LONG/SHORT 滑点方向；
    - fill_now：无效价格（None/<=0）拒单；
    - submit / match：PaperBroker 不应直接使用（submit 抛异常，match 返回空）。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from futures_quant.broker.paper import PaperBroker
from futures_quant.core.types import Direction, Offset, Order, OrderStatus, OrderType, Trade


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def broker():
    """构建 PaperBroker 实例（默认滑点 1 tick）。"""
    return PaperBroker(slippage=1.0, min_tick=1.0)


def _make_order(symbol="rb2401", direction=Direction.LONG, offset=Offset.OPEN,
                quantity=10, price=4000.0, order_id="O000001"):
    """构建测试用 Order。"""
    o = Order(
        symbol=symbol,
        direction=direction,
        offset=offset,
        quantity=quantity,
        order_type=OrderType.MARKET,
        limit_price=None,
        datetime=datetime(2024, 1, 2, 10, 0, 0),
        order_id=order_id,
    )
    o.status = OrderStatus.SUBMITTED
    o.filled_price = None
    o.filled_quantity = 0
    o.reject_reason = ""
    return o


# ---------------------------------------------------------------------------
# fill_now 测试
# ---------------------------------------------------------------------------

def test_fill_now_valid_long(broker):
    """fill_now：买入方向成交价 = price + slippage × tick，状态 FILLED。"""
    order = _make_order(direction=Direction.LONG)
    trades = broker.fill_now(order, price=4000.0)

    assert len(trades) == 1
    t = trades[0]
    assert t.price == 4001.0  # 4000 + 1.0 * 1.0
    assert t.commission == 0.0
    assert order.status == OrderStatus.FILLED
    assert order.filled_price == 4001.0
    assert order.filled_quantity == 10
    assert isinstance(t, Trade)


def test_fill_now_valid_short(broker):
    """fill_now：卖出方向成交价 = price - slippage × tick，状态 FILLED。"""
    order = _make_order(direction=Direction.SHORT)
    trades = broker.fill_now(order, price=4000.0)

    assert len(trades) == 1
    t = trades[0]
    assert t.price == 3999.0  # 4000 - 1.0 * 1.0
    assert order.status == OrderStatus.FILLED
    assert order.filled_price == 3999.0


def test_fill_now_invalid_price_none(broker):
    """fill_now：价格为 None 时拒单（'无有效价格'），不产生成交。"""
    order = _make_order()
    trades = broker.fill_now(order, price=None)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED
    assert order.reject_reason == "无有效价格"


def test_fill_now_invalid_price_zero(broker):
    """fill_now：价格为 0 时拒单。"""
    order = _make_order()
    trades = broker.fill_now(order, price=0.0)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED
    assert order.reject_reason == "无有效价格"


def test_fill_now_invalid_price_negative(broker):
    """fill_now：价格为负数时拒单。"""
    order = _make_order()
    trades = broker.fill_now(order, price=-100.0)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED


def test_fill_now_custom_slippage_tick():
    """自定义滑点和 tick：成交价按 slippage × tick 计算。"""
    broker = PaperBroker(slippage=2.0, min_tick=0.5)
    order = _make_order(direction=Direction.LONG)
    trades = broker.fill_now(order, price=4000.0)

    assert len(trades) == 1
    assert trades[0].price == 4001.0  # 4000 + 2.0 * 0.5


def test_fill_now_trade_fields(broker):
    """成交记录字段应完整填充。"""
    order = _make_order(symbol="cu2401", direction=Direction.SHORT,
                        offset=Offset.CLOSE, quantity=5)
    trades = broker.fill_now(order, price=70000.0)

    assert len(trades) == 1
    t = trades[0]
    assert t.symbol == "cu2401"
    assert t.direction == Direction.SHORT
    assert t.offset == Offset.CLOSE
    assert t.quantity == 5
    assert t.order_id == order.order_id
    assert t.datetime == order.datetime


# ---------------------------------------------------------------------------
# submit / match 测试（PaperBroker 不应直接使用这两个方法）
# ---------------------------------------------------------------------------

def test_submit_raises_runtime_error(broker):
    """submit 应抛出 RuntimeError，提示使用 fill_now。"""
    order = _make_order()
    with pytest.raises(RuntimeError, match="fill_now"):
        broker.submit(order)


def test_match_returns_empty(broker):
    """match 应返回空列表（PaperBroker 不按 bar 撮合）。"""
    bar = MagicMock()
    assert broker.match(bar) == []
