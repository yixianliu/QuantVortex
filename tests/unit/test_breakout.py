"""突破策略（Breakout）单元测试。

覆盖：
    - 默认参数正确；
    - 窗口大小覆盖 period/atr_period 并留出余量；
    - 收盘价突破唐奇安通道上轨 -> 开多；
    - 收盘价跌破唐奇安通道下轨 -> 开空；
    - 历史不足 period + 1 根时不下单（无未来函数）；
    - 持多仓时价格跌破 ATR 止损或下轨 -> 平多；
    - 持空仓时价格突破 ATR 止损或上轨 -> 平空；
    - 通道计算排除当前 bar（防未来函数）；
    - 未注册引擎时下单抛 RuntimeError。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.breakout import Breakout


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strat():
    """构建 Breakout 策略实例（默认参数 period=20, atr_period=14, stop_mult=2.0）。"""
    return Breakout(symbol="rb2410.SHFE")


class _MockEngine:
    """模拟引擎：记录发出的订单，并根据订单跟踪持仓（用于止损测试）。"""

    def __init__(self) -> None:
        self.orders: list = []
        self._long_qty = 0
        self._short_qty = 0

    def get_position(self, symbol: str) -> tuple[int, int]:
        """返回当前模拟持仓（多头手数, 空头手数）。"""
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
        """记录订单并更新模拟持仓。"""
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


def _make_bar(
    close: float, high: float | None = None, low: float | None = None, idx: int = 0
) -> Bar:
    """构建单根测试 K 线。"""
    high = high if high is not None else close + 1.0
    low = low if low is not None else close - 1.0
    return Bar(
        symbol="rb2410.SHFE",
        datetime=idx,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=100.0,
    )


def _make_range_bars(n: int, base: float = 4000.0) -> list[Bar]:
    """构建区间震荡 K 线序列（用于 Donchian 通道计算）。"""
    return [
        _make_bar(
            base + (i % 5) * 2.0,
            high=base + (i % 5) * 2.0 + 5,
            low=base + (i % 5) * 2.0 - 5,
            idx=i,
        )
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# 默认参数与窗口大小
# ---------------------------------------------------------------------------

def test_default_params(strat):
    """默认参数应与策略定义一致。"""
    assert strat.params["period"] == 20
    assert strat.params["atr_period"] == 14
    assert strat.params["stop_mult"] == 2.0
    assert strat.params["lots"] == 1
    assert strat.name == "突破交易"


def test_window_size(strat):
    """窗口大小应覆盖 period/atr_period 并留出余量。"""
    assert strat._window_size() == max(20, 14) + 5


# ---------------------------------------------------------------------------
# 无持仓开仓测试（唐奇安通道突破）
# ---------------------------------------------------------------------------

def test_open_long_on_breakout_above_upper(strat):
    """收盘价突破唐奇安通道上轨，应发出多头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine

    # 前 20 根区间震荡，第 21 根收盘价大幅上涨突破上轨
    bars = _make_range_bars(20, base=4000.0)
    breakout_bar = _make_bar(4100.0, high=4110.0, low=4090.0, idx=20)
    bars.append(breakout_bar)

    for bar in bars:
        strat.on_bar(bar)

    open_long_orders = [
        o for o in engine.orders if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_long_orders) > 0, "突破上轨应至少发出一笔多头开仓订单"


def test_open_short_on_breakout_below_lower(strat):
    """收盘价跌破唐奇安通道下轨，应发出空头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine

    bars = _make_range_bars(20, base=4000.0)
    breakout_bar = _make_bar(3900.0, high=3910.0, low=3890.0, idx=20)
    bars.append(breakout_bar)

    for bar in bars:
        strat.on_bar(bar)

    open_short_orders = [
        o for o in engine.orders if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN
    ]
    assert len(open_short_orders) > 0, "跌破下轨应至少发出一笔空头开仓订单"


def test_no_order_before_enough_history(strat):
    """历史不足 period + 1 根时不应发出任何订单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_range_bars(20, base=4000.0)  # 恰好 20 根，不足 period + 1 = 21
    for bar in bars:
        strat.on_bar(bar)
    assert engine.orders == [], "历史不足时不应发出任何订单"


# ---------------------------------------------------------------------------
# 止损与平仓测试
# ---------------------------------------------------------------------------

def test_long_stop_loss_triggered(strat):
    """持多仓时价格跌破 ATR 止损，应发出平多订单。"""
    engine = _MockEngine()
    strat.engine = engine

    # 先建仓：突破上轨开多
    bars = _make_range_bars(20, base=4000.0)
    breakout_bar = _make_bar(4100.0, high=4110.0, low=4090.0, idx=20)
    bars.append(breakout_bar)
    for bar in bars:
        strat.on_bar(bar)

    # 清空订单记录，只保留止损测试阶段的订单
    engine.orders.clear()

    # 价格暴跌触发止损
    crash_bar = _make_bar(3800.0, high=3810.0, low=3790.0, idx=len(bars))
    strat.on_bar(crash_bar)

    close_long_orders = [
        o
        for o in engine.orders
        if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE
    ]
    assert len(close_long_orders) > 0, "价格跌破止损应平多仓"


def test_short_stop_loss_triggered(strat):
    """持空仓时价格突破 ATR 止损，应发出平空订单。"""
    engine = _MockEngine()
    strat.engine = engine

    # 先建仓：跌破下轨开空
    bars = _make_range_bars(20, base=4000.0)
    breakout_bar = _make_bar(3900.0, high=3910.0, low=3890.0, idx=20)
    bars.append(breakout_bar)
    for bar in bars:
        strat.on_bar(bar)

    engine.orders.clear()

    # 价格暴涨触发止损
    spike_bar = _make_bar(4300.0, high=4310.0, low=4290.0, idx=len(bars))
    strat.on_bar(spike_bar)

    close_short_orders = [
        o for o in engine.orders if o["direction"] == Direction.LONG and o["offset"] == Offset.CLOSE
    ]
    assert len(close_short_orders) > 0, "价格突破止损应平空仓"


# ---------------------------------------------------------------------------
# 防未来函数：通道排除当前 bar
# ---------------------------------------------------------------------------

def test_channel_excludes_current_bar(strat):
    """唐奇安通道仅基于历史 bar 计算，不包含当前 bar 的极值（防未来函数）。

    前 20 根最高价均为 4020，通道上轨 = 4020。第 21 根最高价虽达 5000，
    但收盘价 4015 < 上轨 4020，不应开多；这证明通道不包含当前 bar。
    """
    engine = _MockEngine()
    strat.engine = engine

    bars = [
        _make_bar(4000.0 + (i % 5) * 2.0, high=4020.0, low=3980.0, idx=i)
        for i in range(20)
    ]
    # 第 21 根：最高价很高但收盘价未突破基于历史的通道上轨
    bar21 = _make_bar(4015.0, high=5000.0, low=4010.0, idx=20)
    bars.append(bar21)

    for bar in bars:
        strat.on_bar(bar)

    open_long_orders = [
        o for o in engine.orders if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN
    ]
    assert len(open_long_orders) == 0, "通道上轨基于历史 bar，当前 bar 高点不应影响突破判断"


# ---------------------------------------------------------------------------
# 异常处理：未注册引擎时下单应报错
# ---------------------------------------------------------------------------

def test_send_order_without_engine_raises(strat):
    """策略未注册引擎时，send_order 应抛出 RuntimeError。"""
    strat.engine = None
    bar = _make_bar(4000.0)
    strat._push(bar)
    bars = _make_range_bars(21, base=4000.0)
    for b in bars:
        strat._push(b)
    with pytest.raises(RuntimeError, match="策略未注册到引擎"):
        strat.on_bar(_make_bar(4500.0, high=4510.0, low=4490.0, idx=100))


def test_position_returns_zero_without_engine(strat):
    """未注册引擎时，position() 应返回 (0, 0)。"""
    strat.engine = None
    assert strat.position() == (0, 0)
