"""Ichimoku（一目均衡表）CTA 策略单元测试（事件驱动 API 版）。

背景：内核指标 API 已从「向量化 generate_signals(df)」演进为
「事件驱动 on_bar(bar) + 引擎下单」，本文件同步重写，覆盖：
    - 默认参数 tenkan/kijun/senkou_b 与窗口大小；
    - 收盘价突破上边界 -> 开多；跌破下边界 -> 开空；
    - 区间震荡不产生信号；
    - 历史不足 max(tenkan, kijun)+1 根时不下单（防未来函数守卫）；
    - 持多仓回落破上边界 -> 平多；持空仓反弹破上边界 -> 平空。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.cta.ichimoku import Ichimoku

_SYMBOL = "rb2410.SHFE"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strategy():
    """构建 Ichimoku 策略实例（默认参数 tenkan=9, kijun=26, senkou_b=52）。"""
    return Ichimoku(_SYMBOL)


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
    """构建区间震荡 K 线序列（供 tenkan 通道窗口计算）。"""
    return [
        _make_bar(base + (i % 5) * 2.0,
                  high=base + (i % 5) * 2.0 + 5,
                  low=base + (i % 5) * 2.0 - 5, idx=i)
        for i in range(n)
    ]


def _feed(strategy: Ichimoku, bars: list[Bar]) -> None:
    """逐根喂入 K 线。"""
    for bar in bars:
        strategy.on_bar(bar)


# ---------------------------------------------------------------------------
# 默认参数与窗口
# ---------------------------------------------------------------------------

def test_default_params(strategy):
    """默认参数应与策略定义一致。"""
    assert strategy.params["tenkan"] == 9
    assert strategy.params["kijun"] == 26
    assert strategy.params["senkou_b"] == 52
    assert strategy.params["lots"] == 1
    assert strategy.name == "一目均衡表"


def test_window_size(strategy):
    """窗口大小应为 max(tenkan, kijun, senkou_b) + 10。"""
    assert strategy._window_size() == 62


# ---------------------------------------------------------------------------
# 无持仓开仓
# ---------------------------------------------------------------------------

def test_open_long_on_breakout(strategy):
    """收盘价突破 tenkan 通道上边界，应发出多头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(26)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=26))
    _feed(strategy, bars)
    longs = [o for o in engine.orders
             if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN]
    assert len(longs) >= 1, f"突破上边界应开多，实际订单={engine.orders}"


def test_open_short_on_breakdown(strategy):
    """收盘价跌破 tenkan 通道下边界，应发出空头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(26)
    bars.append(_make_bar(3900.0, high=3910.0, low=3890.0, idx=26))
    _feed(strategy, bars)
    shorts = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN]
    assert len(shorts) >= 1, f"跌破下边界应开空，实际订单={engine.orders}"


def test_no_signal_within_range(strategy):
    """纯区间震荡（通道内波动）不应产生任何订单。"""
    engine = _MockEngine()
    strategy.engine = engine
    _feed(strategy, _make_range_bars(35))
    assert engine.orders == [], f"区间内不应下单，实际={engine.orders}"


def test_insufficient_history_no_order(strategy):
    """历史不足 max(tenkan, kijun)+1=27 根时不应下单（前置守卫）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(26)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=26))
    _feed(strategy, bars[:26])
    assert engine.orders == []


# ---------------------------------------------------------------------------
# 持仓平仓
# ---------------------------------------------------------------------------

def test_close_long_on_pullback(strategy):
    """持多仓时收盘价回落跌破通道上边界，应发出平多单（SHORT CLOSE）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(26)
    bars.append(_make_bar(4100.0, high=4110.0, low=4090.0, idx=26))  # 开多
    _feed(strategy, bars)
    assert engine._long_qty == 1, "前置条件：应持有 1 手多头"
    # 回落：上边界含开多 bar 的 4110 高点，close 4000 低于其上边界即平仓
    _feed(strategy, [_make_bar(4000.0, high=4005.0, low=3995.0, idx=27)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"回落破上边界应平多，实际订单={engine.orders}"


def test_close_short_on_rebound(strategy):
    """持空仓时收盘价反弹突破通道上边界，应发出平空单（LONG CLOSE）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(26)
    bars.append(_make_bar(3900.0, high=3910.0, low=3890.0, idx=26))  # 开空
    _feed(strategy, bars)
    assert engine._short_qty == 1, "前置条件：应持有 1 手空头"
    # 反弹突破上边界（含区间高点 4013）
    _feed(strategy, [_make_bar(4100.0, high=4110.0, low=4090.0, idx=27)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.LONG and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"反弹破上边界应平空，实际订单={engine.orders}"
