"""均值回归策略（MeanReversion）单元测试。

覆盖：
    - 默认参数正确；
    - 窗口大小 = period + 5；
    - 价格跌破布林带下轨 -> 开多；
    - 价格突破布林带上轨 -> 开空；
    - 持多仓且价格回到中轨之上 -> 平多；
    - 持空仓且价格回到中轨之下 -> 平空；
    - 历史不足 period + 1 根时不下单；
    - 未注册引擎时下单抛 RuntimeError。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.mean_reversion import MeanReversion


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strat():
    """构建 MeanReversion 策略实例（默认参数 period=20, num_std=2.0）。"""
    return MeanReversion(symbol="rb2410.SHFE")


class _MockEngine:
    """模拟引擎：记录发出的订单，并根据订单跟踪持仓。"""

    def __init__(self) -> None:
        self.orders: list = []
        self._long_qty = 0
        self._short_qty = 0

    def get_position(self, symbol: str) -> tuple[int, int]:
        return self._long_qty, self._short_qty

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
        if offset == Offset.OPEN:
            if direction == Direction.LONG:
                self._long_qty += quantity
            else:
                self._short_qty += quantity
        elif offset == Offset.CLOSE:
            if direction == Direction.SHORT:  # 平多
                self._long_qty = max(0, self._long_qty - quantity)
            else:  # 平空
                self._short_qty = max(0, self._short_qty - quantity)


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


def _make_tight_bars(n: int, base: float = 4000.0) -> list[Bar]:
    """构建窄幅震荡 K 线（用于布林带计算，收敛于 base 附近）。"""
    return [_make_bar(base + (i % 3 - 1) * 0.5, i) for i in range(n)]


# ---------------------------------------------------------------------------
# 默认参数与窗口大小
# ---------------------------------------------------------------------------

def test_default_params(strat):
    assert strat.params["period"] == 20
    assert strat.params["num_std"] == 2.0
    assert strat.params["lots"] == 1
    assert strat.name == "均值回归"


def test_window_size(strat):
    assert strat._window_size() == 20 + 5


# ---------------------------------------------------------------------------
# 历史不足时不下单
# ---------------------------------------------------------------------------

def test_insufficient_history_no_order(strat):
    """历史不足 period + 1 = 21 根时不应发出任何订单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_tight_bars(20)  # 只有 20 根，不足 21
    for bar in bars:
        strat.on_bar(bar)
    assert engine.orders == [], "历史不足时不应下单"


# ---------------------------------------------------------------------------
# 无持仓开仓
# ---------------------------------------------------------------------------

def test_price_below_lower_band_opens_long(strat):
    """价格跌破布林带下轨，应发出多头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_tight_bars(20, base=4000.0)
    # 第 21 根价格大幅下跌，跌破基于前 20 根的布林带下轨
    breakout_bar = _make_bar(3980.0, 20)
    bars.append(breakout_bar)

    for bar in bars:
        strat.on_bar(bar)

    open_long = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_long) > 0, "跌破下轨应开多"


def test_price_above_upper_band_opens_short(strat):
    """价格突破布林带上轨，应发出空头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_tight_bars(20, base=4000.0)
    breakout_bar = _make_bar(4020.0, 20)
    bars.append(breakout_bar)

    for bar in bars:
        strat.on_bar(bar)

    open_short = [
        o for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN
    ]
    assert len(open_short) > 0, "突破上轨应开空"


# ---------------------------------------------------------------------------
# 持仓平仓
# ---------------------------------------------------------------------------

def test_long_closes_above_middle(strat):
    """持多仓时价格回到中轨之上，应平多。"""
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_tight_bars(20, base=4000.0)
    # 先开多：跌破下轨
    bars.append(_make_bar(3980.0, 20))
    for bar in bars:
        strat.on_bar(bar)

    engine.orders.clear()

    # 价格回到中轨以上 → 平多
    bars.append(_make_bar(4002.0, 21))
    for bar in bars[21:]:
        strat.on_bar(bar)

    close_long = [
        o for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE
    ]
    assert len(close_long) > 0, "价格回到中轨之上应平多"


def test_short_closes_below_middle(strat):
    """持空仓时价格回到中轨之下，应平空。"""
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_tight_bars(20, base=4000.0)
    # 先开空：突破上轨
    bars.append(_make_bar(4020.0, 20))
    for bar in bars:
        strat.on_bar(bar)

    engine.orders.clear()

    # 价格回到中轨以下 → 平空
    bars.append(_make_bar(3998.0, 21))
    for bar in bars[21:]:
        strat.on_bar(bar)

    close_short = [
        o for o in engine.orders
        if o["direction"] == Direction.LONG and o["offset"] == Offset.CLOSE
    ]
    assert len(close_short) > 0, "价格回到中轨之下应平空"


# ---------------------------------------------------------------------------
# 异常处理
# ---------------------------------------------------------------------------

def test_send_order_without_engine_raises(strat):
    """策略未注册引擎时，send_order 应抛出 RuntimeError。"""
    strat.engine = None
    bar = _make_bar(4000.0)
    strat._push(bar)
    bars = _make_tight_bars(21)
    for b in bars:
        strat._push(b)
    with pytest.raises(RuntimeError, match="策略未注册到引擎"):
        strat.on_bar(_make_bar(3900.0, 100))


def test_position_returns_zero_without_engine(strat):
    """未注册引擎时，position() 应返回 (0, 0)。"""
    strat.engine = None
    assert strat.position() == (0, 0)
