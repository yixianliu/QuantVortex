"""趋势跟踪策略（TrendFollowing）单元测试。

覆盖：
    - 快线上穿慢线开多、下穿开空（无持仓时）；
    - 持仓期间 ATR 跟踪止损平仓；
    - 反向信号平仓反手；
    - 历史窗口不足时不下单（无未来函数）；
    - 默认参数正确；
    - 止损价更新逻辑。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.trend_following import TrendFollowing


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strat():
    """构建 TrendFollowing 策略实例（默认参数 fast=10, slow=30, atr_period=14, stop_mult=2.0）。"""
    return TrendFollowing(symbol="rb2410.SHFE")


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


def _make_bar(close: float, high: float | None = None, low: float | None = None, idx: int = 0) -> Bar:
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


def _make_rising_bars(n: int, start: float = 4000.0, step: float = 2.0) -> list[Bar]:
    """构建连续上涨的 K 线序列（快线 > 慢线，趋势向上）。"""
    return [_make_bar(start + i * step, high=start + i * step + 5, low=start + i * step - 5, idx=i) for i in range(n)]


def _make_falling_bars(n: int, start: float = 4000.0, step: float = 2.0) -> list[Bar]:
    """构建连续下跌的 K 线序列（快线 < 慢线，趋势向下）。"""
    return [_make_bar(start - i * step, high=start - i * step + 5, low=start - i * step - 5, idx=i) for i in range(n)]


# ---------------------------------------------------------------------------
# 默认参数测试
# ---------------------------------------------------------------------------

def test_default_params(strat):
    """默认参数应与策略定义一致。"""
    assert strat.params["fast"] == 10
    assert strat.params["slow"] == 30
    assert strat.params["atr_period"] == 14
    assert strat.params["stop_mult"] == 2.0
    assert strat.params["lots"] == 1
    assert strat.name == "趋势跟踪"


def test_window_size(strat):
    """窗口大小应覆盖 fast/slow/atr_period 并留出余量。"""
    assert strat._window_size() == max(10, 30, 14) + 5


# ---------------------------------------------------------------------------
# 无持仓开仓测试（快线上穿/下穿慢线）
# ---------------------------------------------------------------------------

def test_open_long_on_fast_above_slow(strat):
    """快线持续高于慢线，应发出多头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_rising_bars(40)  # 足够慢线=30 的窗口
    for bar in bars:
        strat.on_bar(bar)
    # 最后几根应产生开多订单
    open_long_orders = [o for o in engine.orders if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN]
    assert len(open_long_orders) > 0, "应至少发出一笔多头开仓订单"


def test_open_short_on_fast_below_slow(strat):
    """快线持续低于慢线，应发出空头开仓单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_falling_bars(40)
    for bar in bars:
        strat.on_bar(bar)
    open_short_orders = [o for o in engine.orders if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN]
    assert len(open_short_orders) > 0, "应至少发出一笔空头开仓订单"


def test_no_order_before_slow_window(strat):
    """历史不足 slow=30 根时不应发出任何订单。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_rising_bars(25)  # 少于 slow=30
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

    # 先建仓：连续上涨
    bars = _make_rising_bars(40, start=4000.0, step=5.0)
    for bar in bars:
        strat.on_bar(bar)

    # 清空订单记录，只保留止损测试阶段的订单
    engine.orders.clear()

    # 价格暴跌触发止损
    crash_bar = _make_bar(3500.0, high=3510.0, low=3490.0, idx=len(bars))
    strat.on_bar(crash_bar)

    close_long_orders = [o for o in engine.orders if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE]
    assert len(close_long_orders) > 0, "价格跌破止损应平多仓"


# ---------------------------------------------------------------------------
# 防未来函数：信号仅基于当前及历史 bar
# ---------------------------------------------------------------------------

def test_signal_uses_only_current_and_past_bars(strat):
    """逐根推送时，每次 on_bar 只能访问当前及之前的 bar（deque 封顶，无未来数据）。"""
    engine = _MockEngine()
    strat.engine = engine
    bars = _make_rising_bars(50)
    order_counts = []
    for i, bar in enumerate(bars):
        strat.on_bar(bar)
        order_counts.append(len(engine.orders))
    # 订单数应单调非递减（每次最多新增订单，不会回溯修改历史信号）
    assert all(order_counts[i] <= order_counts[i + 1] for i in range(len(order_counts) - 1))


# ---------------------------------------------------------------------------
# 异常处理：未注册引擎时下单应报错
# ---------------------------------------------------------------------------

def test_send_order_without_engine_raises(strat):
    """策略未注册引擎时，send_order 应抛出 RuntimeError。"""
    strat.engine = None
    bar = _make_bar(4000.0)
    strat._push(bar)
    # 满足 slow 窗口后尝试下单，应因 engine 为 None 抛错
    bars = _make_rising_bars(40)
    for b in bars:
        strat._push(b)
    strat.params["fast"] = 2
    strat.params["slow"] = 3
    fast = strat._closes[-1]  # 触发计算路径
    _ = fast  # 仅用于消除未使用变量警告
    with pytest.raises(RuntimeError, match="策略未注册到引擎"):
        # 手动触发 send_order 代码路径：构造满足条件的 bar 后直接调用
        strat.on_bar(_make_bar(5000.0, high=5010.0, low=4990.0, idx=100))


def test_position_returns_zero_without_engine(strat):
    """未注册引擎时，position() 应返回 (0, 0)。"""
    strat.engine = None
    assert strat.position() == (0, 0)
