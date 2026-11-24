"""马丁策略（Martingale）单元测试。

覆盖：
    - 默认参数正确；
    - 窗口大小 = rsi_period + 5；
    - RSI 超卖 + 空仓 + 未达层数上限 -> 以 base_qty * multiplier^layer 开多；
    - 触达止盈 -> 平仓并重置层数为 0；
    - 触达止损 -> 平仓并把层数 +1（下次开仓倍数更大）；
    - 层数达 max_layers 后不再开新仓；
    - 历史不足 rsi_period + 1 根时不下单；
    - 未注册引擎时下单抛 RuntimeError。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.martingale import Martingale


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strat():
    """构建 Martingale 策略实例（默认参数）。"""
    return Martingale(symbol="rb2410.SHFE")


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
        high=close + 1.0,
        low=close - 1.0,
        close=close,
        volume=100.0,
    )


def _make_declining_bars(n: int, start: float = 4000.0, step: float = -10.0) -> list[Bar]:
    """构建连续下跌的 K 线（用于制造 RSI 超卖）。"""
    return [_make_bar(start + i * step, i) for i in range(n)]


# ---------------------------------------------------------------------------
# 默认参数与窗口大小
# ---------------------------------------------------------------------------

def test_default_params(strat):
    assert strat.params["base_qty"] == 1
    assert strat.params["multiplier"] == 2
    assert strat.params["max_layers"] == 4
    assert strat.params["rsi_period"] == 14
    assert strat.params["oversold"] == 30
    assert strat.params["overbought"] == 55
    assert strat.params["take_profit"] == 0.01
    assert strat.params["stop_loss"] == 0.02
    assert strat.name == "马丁策略"


def test_window_size(strat):
    assert strat._window_size() == 14 + 5


# ---------------------------------------------------------------------------
# 历史不足时不下单
# ---------------------------------------------------------------------------

def test_insufficient_history_no_order(strat):
    """历史不足 rsi_period + 1 = 15 根时不应发出任何订单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_declining_bars(14)  # 只有 14 根，不足 15
    for bar in bars:
        strat.on_bar(bar)
    assert engine.orders == [], "历史不足时不应下单"


# ---------------------------------------------------------------------------
# 超卖开仓
# ---------------------------------------------------------------------------

def test_oversold_opens_long_layer0(strat):
    """RSI 超卖且空仓，layer=0 -> 以 base_qty * multiplier^0 = 1 手开多。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_declining_bars(20, start=4000.0, step=-15.0)  # 充分下跌制造超卖
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 1
    assert open_orders[0]["quantity"] == 1  # base_qty * 2^0 = 1


# ---------------------------------------------------------------------------
# 止盈与止损
# ---------------------------------------------------------------------------

def test_take_profit_closes_and_resets_layer(strat):
    """触达止盈 -> 平仓并重置 layer=0。"""
    strat.params["take_profit"] = 0.01
    strat.params["stop_loss"] = 0.05  # 止损设宽，避免先触发止损
    engine = _MockEngine()
    strat.engine = engine

    # 先建仓：超卖开多，入场价由策略在首次超卖时记录
    bars = _make_declining_bars(20, start=4000.0, step=-15.0)
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 1
    entry_price = strat._entry  # 策略记录的入场价（首次超卖时的 bar close）

    engine.orders.clear()

    # 价格上涨触达止盈：entry * 1.01
    tp_price = entry_price * (1 + strat.params["take_profit"]) + 1.0
    strat.on_bar(_make_bar(tp_price, len(bars)))

    close_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE
    ]
    assert len(close_orders) == 1
    assert strat._layer == 0, "止盈后 layer 应重置为 0"
    assert strat._side == 0, "止盈后 side 应为 0"
    assert strat._entry is None, "止盈后 entry 应清空"


def test_stop_loss_closes_and_increments_layer(strat):
    """触达止损 -> 平仓并把 layer +1。"""
    strat.params["take_profit"] = 0.05  # 止盈设宽，避免先触发止盈
    strat.params["stop_loss"] = 0.02
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_declining_bars(20, start=4000.0, step=-15.0)
    for bar in bars:
        strat.on_bar(bar)

    entry_price = bars[-1].close
    engine.orders.clear()

    # 价格下跌触达止损：entry * (1 - 0.02)
    sl_price = entry_price * (1 - strat.params["stop_loss"]) - 1.0
    strat.on_bar(_make_bar(sl_price, len(bars)))

    close_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE
    ]
    assert len(close_orders) == 1
    assert strat._layer == 1, "止损后 layer 应 +1"
    assert strat._side == 0
    assert strat._entry is None


# ---------------------------------------------------------------------------
# 层数封顶
# ---------------------------------------------------------------------------

def test_max_layers_reached_no_new_position(strat):
    """layer 达到 max_layers 后不再开新仓。"""
    strat.params["take_profit"] = 0.05
    strat.params["stop_loss"] = 0.02
    engine = _MockEngine()
    strat.engine = engine

    # 连续触发 stop_loss，把 layer 推到 max_layers=4
    for _ in range(strat.params["max_layers"] + 1):
        bars = _make_declining_bars(20, start=4000.0, step=-15.0)
        for bar in bars:
            strat.on_bar(bar)
        entry_price = bars[-1].close
        sl_price = entry_price * (1 - strat.params["stop_loss"]) - 1.0
        strat.on_bar(_make_bar(sl_price, len(bars)))
        engine.orders.clear()

    # 此时 layer 应已封顶，超卖条件下不应再开新仓
    bars = _make_declining_bars(20, start=4000.0, step=-15.0)
    for bar in bars:
        strat.on_bar(bar)

    open_orders = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_orders) == 0, "layer 封顶后不应再开新仓"


# ---------------------------------------------------------------------------
# 异常处理
# ---------------------------------------------------------------------------

def test_send_order_without_engine_raises(strat):
    """策略未注册引擎时，send_order 应抛出 RuntimeError。"""
    strat.engine = None
    bar = _make_bar(4000.0)
    strat._push(bar)
    bars = _make_declining_bars(15)
    for b in bars:
        strat._push(b)
    with pytest.raises(RuntimeError, match="策略未注册到引擎"):
        strat.on_bar(_make_bar(3500.0, 100))


def test_position_returns_zero_without_engine(strat):
    """未注册引擎时，position() 应返回 (0, 0)。"""
    strat.engine = None
    assert strat.position() == (0, 0)
