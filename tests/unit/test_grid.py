"""网格策略（Grid）单元测试。

覆盖：
    - 默认参数正确；
    - center_price 为 None 时以首根收盘价为中枢；
    - 价格低于中枢（下跌网格层数增加）-> 目标持仓增加，发出买入开仓单；
    - 价格高于中枢（上涨网格层数减少）-> 目标持仓减少，发出卖出平仓单；
    - grid_count 封顶最大持仓，防止无底加仓；
    - center_price 指定时使用给定值而非首根收盘价；
    - 位于中枢附近（level=0）时不下单。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.grid import Grid


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strat():
    """构建 Grid 策略实例（默认参数）。"""
    return Grid(symbol="rb2410.SHFE")


class _MockEngine:
    """模拟引擎：记录发出的订单，并根据订单跟踪持仓。"""

    def __init__(self) -> None:
        self.orders: list = []
        self._long_qty = 0

    def get_position(self, symbol: str) -> tuple[int, int]:
        return self._long_qty, 0

    def send_order(
        self,
        symbol: str,
        direction: Direction,
        offset: Offset,
        quantity: int,
        order_type=None,
        limit_price: float | None = None,
    ) -> None:
        self.orders.append(
            {
                "symbol": symbol,
                "direction": direction,
                "offset": offset,
                "quantity": quantity,
                "order_type": order_type,
                "limit_price": limit_price,
            }
        )
        if offset == Offset.OPEN and direction == Direction.LONG:
            self._long_qty += quantity
        elif offset == Offset.CLOSE and direction == Direction.SHORT:
            self._long_qty = max(0, self._long_qty - quantity)


def _make_bar(close: float, idx: int = 0) -> Bar:
    return Bar(
        symbol="rb2410.SHFE",
        datetime=idx,
        open=close,
        high=close + 2.0,
        low=close - 2.0,
        close=close,
        volume=100.0,
    )


# ---------------------------------------------------------------------------
# 默认参数与窗口大小
# ---------------------------------------------------------------------------

def test_default_params(strat):
    assert strat.params["center_price"] is None
    assert strat.params["grid_step"] == 20.0
    assert strat.params["grid_count"] == 10
    assert strat.params["lots_per_grid"] == 1
    assert strat.name == "网格交易"


# ---------------------------------------------------------------------------
# 中枢初始化
# ---------------------------------------------------------------------------

def test_center_defaults_to_first_close(strat):
    """center_price 为 None 时，应以首根 bar 收盘价作为中枢。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = [_make_bar(4000.0, 0), _make_bar(3980.0, 1), _make_bar(3960.0, 2)]
    for bar in bars:
        strat.on_bar(bar)
    assert strat._center == 4000.0


def test_center_uses_specified_value(strat):
    """center_price 指定时应使用给定值。"""
    strat.params["center_price"] = 4200.0
    engine = _MockEngine()
    strat.engine = engine
    bars = [_make_bar(4000.0, 0), _make_bar(4010.0, 1)]
    for bar in bars:
        strat.on_bar(bar)
    assert strat._center == 4200.0


# ---------------------------------------------------------------------------
# 网格买卖逻辑
# ---------------------------------------------------------------------------

def test_price_below_center_buys(strat):
    """价格低于中枢，level 增加，目标持仓增加，发出买入开仓单。"""
    strat.params["center_price"] = 4000.0
    strat.params["grid_step"] = 20.0
    strat.params["lots_per_grid"] = 1
    engine = _MockEngine()
    strat.engine = engine

    bars = [
        _make_bar(4000.0, 0),  # 中枢
        _make_bar(3980.0, 1),  # 跌 1 格 (20) -> level=1 -> 目标 1 手 -> 买入 1 手
    ]
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 1
    assert open_orders[0]["quantity"] == 1


def test_price_far_below_center_buys_more(strat):
    """价格跌破多个网格，应买入对应层数的手数。"""
    strat.params["center_price"] = 4000.0
    strat.params["grid_step"] = 20.0
    strat.params["lots_per_grid"] = 1
    engine = _MockEngine()
    strat.engine = engine

    bars = [
        _make_bar(4000.0, 0),
        _make_bar(3940.0, 1),  # 跌 3 格 -> level=3 -> 目标 3 手 -> 买入 3 手
    ]
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 1
    assert open_orders[0]["quantity"] == 3


def test_price_above_center_closes(strat):
    """价格高于中枢且已持仓，目标持仓减少，发出卖出平仓单。"""
    strat.params["center_price"] = 4000.0
    strat.params["grid_step"] = 20.0
    strat.params["lots_per_grid"] = 1
    engine = _MockEngine()
    strat.engine = engine

    # 先建仓：价格跌破中枢 1 格
    bars = [
        _make_bar(4000.0, 0),
        _make_bar(3980.0, 1),  # level=1 -> 买入 1 手
    ]
    for bar in bars:
        strat.on_bar(bar)

    # 清空订单记录，模拟下一根 bar
    engine.orders.clear()
    bars2 = [
        _make_bar(4020.0, 2),  # level=0 -> 目标 0 手 -> 平多 1 手
    ]
    for bar in bars2:
        strat.on_bar(bar)

    close_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE
    ]
    assert len(close_orders) == 1
    assert close_orders[0]["quantity"] == 1


def test_grid_count_caps_position(strat):
    """grid_count 封顶最大持仓，即使价格大幅下跌也不应超出上限。"""
    strat.params["center_price"] = 4000.0
    strat.params["grid_step"] = 20.0
    strat.params["grid_count"] = 3
    strat.params["lots_per_grid"] = 1
    engine = _MockEngine()
    strat.engine = engine

    bars = [
        _make_bar(4000.0, 0),
        _make_bar(3900.0, 1),  # 跌 5 格 -> level=5，但 grid_count=3 封顶 -> 目标 3 手
    ]
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 1
    assert open_orders[0]["quantity"] == 3  # 被 grid_count 封顶


def test_at_center_no_order(strat):
    """价格恰好等于中枢，level=0，目标持仓=0，不应下单。"""
    strat.params["center_price"] = 4000.0
    strat.params["grid_step"] = 20.0
    engine = _MockEngine()
    strat.engine = engine

    bars = [_make_bar(4000.0, 0), _make_bar(4000.0, 1)]
    for bar in bars:
        strat.on_bar(bar)

    assert engine.orders == [], "价格在中枢附近不应下单"
