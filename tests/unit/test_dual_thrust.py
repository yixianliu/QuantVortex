"""Dual Thrust CTA 策略单元测试（事件驱动 API 版）。

背景：内核指标 API 已从「向量化 generate_signals(df)」演进为
「事件驱动 on_bar(bar) + 引擎下单」，本文件同步重写，覆盖：
    - 默认参数与窗口大小；
    - 收盘价突破上阈值 -> 开多；跌破下阈值 -> 开空；
    - 区间震荡不产生信号；
    - 历史不足 n+1 根时不下单（防未来函数守卫）；
    - 持多仓回落跌破下轨 -> 平多；持空仓反弹破上轨 -> 平空。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.cta.dual_thrust import DualThrust

_SYMBOL = "rb2410.SHFE"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strategy():
    """构建 DualThrust 策略实例（n=20, k=0.5，与旧用例参数一致）。"""
    return DualThrust(_SYMBOL, {"n": 20, "k": 0.5})


class _MockEngine:
    """模拟引擎：记录订单并跟踪持仓，供 position() 查询。"""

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
            {"direction": direction, "offset": offset, "quantity": quantity}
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


def _make_bar(close: float, high: float | None = None, low: float | None = None,
              idx: int = 0) -> Bar:
    """构建单根测试 K 线。"""
    high = high if high is not None else close + 1.0
    low = low if low is not None else close - 1.0
    return Bar(symbol=_SYMBOL, datetime=idx, open=close, high=high, low=low,
               close=close, volume=100.0)


def _make_range_bars(n: int, base: float = 4000.0) -> list[Bar]:
    """构建区间震荡 K 线序列（供唐奇安通道窗口计算）。"""
    return [
        _make_bar(base + (i % 5) * 2.0,
                  high=base + (i % 5) * 2.0 + 5,
                  low=base + (i % 5) * 2.0 - 5, idx=i)
        for i in range(n)
    ]


def _feed(strategy: DualThrust, bars: list[Bar]) -> None:
    """逐根喂入 K 线。"""
    for bar in bars:
        strategy.on_bar(bar)


# ---------------------------------------------------------------------------
# 默认参数与窗口
# ---------------------------------------------------------------------------

def test_default_params(strategy):
    """默认参数应与策略定义一致。"""
    assert strategy.params["n"] == 20
    assert strategy.params["k"] == 0.5
    assert strategy.params["lots"] == 1
    assert strategy.name == "双线突破"


def test_window_size(strategy):
    """窗口大小应为 n + 5 留余量。"""
    assert strategy._window_size() == 25


# ---------------------------------------------------------------------------
# 无持仓开仓
# ---------------------------------------------------------------------------

def test_open_long_on_breakout(strategy):
    """收盘价突破上阈值（close_prev + k*range），应发出多头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(20)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=20))
    _feed(strategy, bars)
    longs = [o for o in engine.orders
             if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN]
    assert len(longs) >= 1, f"突破上阈值应开多，实际订单={engine.orders}"


def test_open_short_on_breakdown(strategy):
    """收盘价跌破下阈值（close_prev - k*range），应发出空头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(20)
    bars.append(_make_bar(3900.0, high=3910.0, low=3890.0, idx=20))
    _feed(strategy, bars)
    shorts = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN]
    assert len(shorts) >= 1, f"跌破下阈值应开空，实际订单={engine.orders}"


def test_no_signal_within_range(strategy):
    """纯区间震荡（未触及阈值）不应产生任何订单。"""
    engine = _MockEngine()
    strategy.engine = engine
    _feed(strategy, _make_range_bars(30))
    assert engine.orders == [], f"区间内不应下单，实际={engine.orders}"


def test_insufficient_history_no_order(strategy):
    """历史不足 n+1=21 根时不应下单（前置守卫，防未来函数）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(20)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=20))
    # 只喂前 20 根（不足 21），随后断言无订单
    _feed(strategy, bars[:20])
    assert engine.orders == []


# ---------------------------------------------------------------------------
# 持仓平仓
# ---------------------------------------------------------------------------

def test_close_long_on_break_below_lower(strategy):
    """持多仓时收盘价跌破通道下轨，应发出平多单（SHORT CLOSE）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(20)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=20))  # 开多
    _feed(strategy, bars)
    assert engine._long_qty == 1, "前置条件：应持有 1 手多头"
    # 回落跌破下轨（下轨为窗口历史最低价，不含当前 bar）
    _feed(strategy, [_make_bar(3900.0, high=3910.0, low=3890.0, idx=21)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"跌破下轨应平多，实际订单={engine.orders}"


def test_close_short_on_break_above_upper(strategy):
    """持空仓时收盘价突破通道上轨，应发出平空单（LONG CLOSE）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(20)
    bars.append(_make_bar(3900.0, high=3910.0, low=3890.0, idx=20))  # 开空
    _feed(strategy, bars)
    assert engine._short_qty == 1, "前置条件：应持有 1 手空头"
    # 反弹突破上轨
    _feed(strategy, [_make_bar(4100.0, high=4110.0, low=4090.0, idx=21)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.LONG and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"突破上轨应平空，实际订单={engine.orders}"
