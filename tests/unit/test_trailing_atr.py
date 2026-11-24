"""Trailing ATR CTA 策略单元测试（事件驱动 API 版）。

背景：内核指标 API 已从「向量化 generate_signals(df)」演进为
「事件驱动 on_bar(bar) + 引擎下单」，atr_last 现为标量返回，
本文件同步重写，覆盖：
    - 默认参数 n=14, k=3.0 与窗口大小；
    - 收盘价突破「前收 + k*ATR」开多 / 跌破「前收 - k*ATR」开空；
    - 区间震荡不产生信号；
    - 历史不足 n+1 根时不下单（防未来函数守卫）；
    - 持多仓跌破前根止损价 -> 平多；持空仓突破前根止损价 -> 平空。
"""

from __future__ import annotations

import pytest

from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.strategy.cta.trailing_atr import TrailingATR

_SYMBOL = "rb2410.SHFE"


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def strategy():
    """构建 TrailingATR 策略实例（n=14, k=3.0，与旧用例参数一致）。"""
    return TrailingATR(_SYMBOL, {"n": 14, "k": 3.0})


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


def _make_bar(close: float, idx: int, high: float | None = None,
              low: float | None = None) -> Bar:
    """构建单根测试 K 线。"""
    high = high if high is not None else close + 1.0
    low = low if low is not None else close - 1.0
    return Bar(symbol=_SYMBOL, datetime=idx, open=close, high=high, low=low,
               close=close, volume=100.0)


def _make_range_bars(n: int, base: float = 4000.0) -> list[Bar]:
    """构建区间震荡 K 线序列（供 ATR 窗口计算）。"""
    return [
        _make_bar(base + (i % 5) * 2.0, i,
                  high=base + (i % 5) * 2.0 + 5,
                  low=base + (i % 5) * 2.0 - 5)
        for i in range(n)
    ]


def _feed(strategy: TrailingATR, bars: list[Bar]) -> None:
    """逐根喂入 K 线。"""
    for bar in bars:
        strategy.on_bar(bar)


# ---------------------------------------------------------------------------
# 默认参数与窗口
# ---------------------------------------------------------------------------

def test_default_params(strategy):
    """默认参数应与策略定义一致。"""
    assert strategy.params["n"] == 14
    assert strategy.params["k"] == 3.0
    assert strategy.params["lots"] == 1
    assert strategy.name == "ATR trailing"


def test_window_size(strategy):
    """窗口大小应为 n + 5 留余量。"""
    assert strategy._window_size() == 19


# ---------------------------------------------------------------------------
# 无持仓开仓
# ---------------------------------------------------------------------------

def test_open_long_on_breakout(strategy):
    """收盘价突破「前收 + k*ATR」，应发出多头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(14)
    bars.append(_make_bar(4100.0, 14, high=4110.0, low=4090.0))
    _feed(strategy, bars)
    longs = [o for o in engine.orders
             if o["direction"] == Direction.LONG and o["offset"] == Offset.OPEN]
    assert len(longs) >= 1, f"突破上阈值应开多，实际订单={engine.orders}"


def test_open_short_on_breakdown(strategy):
    """收盘价跌破「前收 - k*ATR」，应发出空头开仓单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(14)
    bars.append(_make_bar(3900.0, 14, high=3910.0, low=3890.0))
    _feed(strategy, bars)
    shorts = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.OPEN]
    assert len(shorts) >= 1, f"跌破下阈值应开空，实际订单={engine.orders}"


def test_no_signal_within_range(strategy):
    """纯区间震荡（波动远小于 k*ATR）不应产生任何订单。"""
    engine = _MockEngine()
    strategy.engine = engine
    _feed(strategy, _make_range_bars(25))
    assert engine.orders == [], f"区间内不应下单，实际={engine.orders}"


def test_insufficient_history_no_order(strategy):
    """历史不足 n+1=15 根时不应下单（前置守卫，防未来函数）。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(14)
    bars.append(_make_bar(4100.0, 14, high=4110.0, low=4090.0))
    _feed(strategy, bars[:14])
    assert engine.orders == []


# ---------------------------------------------------------------------------
# 持仓跟踪止损平仓
# ---------------------------------------------------------------------------

def test_long_trailing_stop_close(strategy):
    """持多仓后价格回落跌破前根锁定的止损价，应发出平多单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(14)
    bars.append(_make_bar(4100.0, 14, high=4110.0, low=4090.0))  # 开多
    _feed(strategy, bars)
    assert engine._long_qty == 1, "前置条件：应持有 1 手多头"
    # 第 15 根：温和回落，止损价被锁定在 close 之下（不触发平仓）
    _feed(strategy, [_make_bar(4040.0, 15, high=4045.0, low=4035.0)])
    # 第 16 根：继续下跌跌破已锁定止损价 → 平多
    _feed(strategy, [_make_bar(3900.0, 16, high=3910.0, low=3890.0)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.SHORT and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"跌破跟踪止损应平多，实际订单={engine.orders}"


def test_short_trailing_stop_close(strategy):
    """持空仓后价格反弹突破前根锁定的止损价，应发出平空单。"""
    engine = _MockEngine()
    strategy.engine = engine
    bars = _make_range_bars(14)
    bars.append(_make_bar(3900.0, 14, high=3910.0, low=3890.0))  # 开空
    _feed(strategy, bars)
    assert engine._short_qty == 1, "前置条件：应持有 1 手空头"
    # 第 15 根：温和反弹，止损价锁定在 close 之上（不触发平仓）
    _feed(strategy, [_make_bar(3960.0, 15, high=3965.0, low=3955.0)])
    # 第 16 根：继续反弹突破已锁定止损价 → 平空
    _feed(strategy, [_make_bar(4100.0, 16, high=4110.0, low=4090.0)])
    closes = [o for o in engine.orders
              if o["direction"] == Direction.LONG and o["offset"] == Offset.CLOSE]
    assert len(closes) >= 1, f"突破跟踪止损应平空，实际订单={engine.orders}"
