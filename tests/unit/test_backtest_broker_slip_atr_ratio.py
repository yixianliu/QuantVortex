"""BacktestBroker 比例滑点 / ATR 自适应滑点模式单元测试。

覆盖：
    - ratio 模式：成交价 = open ± open × slip_ratio，再对齐 min_tick；
    - atr 模式：slip_ticks = max(1, slip_atr_k × ATR / close × 100)，仅用历史数据；
    - 历史不足 / bar.open 或 close 为 NaN/非正 时回落 fixed 滑点；
    - 涨跌停拦截在 atr/ratio 模式下仍然生效；
    - 未知合约回落默认 min_tick。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

from futures_quant.broker.backtest_broker import BacktestBroker
from futures_quant.core.types import Bar, Direction, Offset, OrderStatus, OrderType


def _make_broker(**kwargs):
    """构建带默认参数的 BacktestBroker。"""
    defaults = dict(
        slippage=1.0,
        min_tick=1.0,
        multiplier=10.0,
        slip_mode="fixed",
        slip_ratio=0.0,
        slip_atr_k=0.5,
        atr_window=14,
        limit_up_pct=0.04,
        limit_down_pct=0.04,
        pending_expire_bars=5,
    )
    defaults.update(kwargs)
    return BacktestBroker(**defaults)


def _make_contract(symbol="rb2401", mult=10.0, fee=3.0, tick=1.0):
    """构建模拟合约对象。"""
    c = MagicMock()
    c.symbol = symbol
    c.multiplier = mult
    c.commission_per_lot = fee
    c.close_today_commission_ratio = 1.0
    c.min_price_tick = tick
    return c


def _make_order(symbol="rb2401", direction=Direction.LONG, offset=Offset.OPEN,
                quantity=10, order_type=OrderType.MARKET, limit_price=None,
                dt=None, order_id="O000001"):
    """构建模拟委托单。"""
    if dt is None:
        dt = datetime(2024, 1, 2, 10, 0, 0)
    o = MagicMock()
    o.symbol = symbol
    o.direction = direction
    o.offset = offset
    o.quantity = quantity
    o.order_type = order_type
    o.limit_price = limit_price
    o.datetime = dt
    o.order_id = order_id
    o.status = OrderStatus.SUBMITTED
    o.filled_price = None
    o.filled_quantity = 0
    o.reject_reason = ""
    o.bars_alive = 0
    return o


def _make_bar(symbol="rb2401", open_=4000.0, high=4010.0, low=3990.0, close=4000.0,
              prev_settle=None, dt=None):
    """构建测试用 Bar，prev_settle 用于涨跌停判定。"""
    if dt is None:
        dt = datetime(2024, 1, 2, 10, 0, 0)
    return Bar(
        symbol=symbol,
        datetime=dt,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=1000,
        open_interest=500,
        prev_settle=prev_settle,
    )


# ---------------------------------------------------------------------------
# ratio 模式
# ---------------------------------------------------------------------------

def test_ratio_slippage_long():
    """ratio 模式：买入成交价 = open + open × slip_ratio，对齐 tick。"""
    broker = _make_broker(slip_mode="ratio", slip_ratio=0.001, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = _make_order(direction=Direction.LONG, order_id="O000010")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # slip_price = 4000 × 0.001 = 4.0，ticks = 4.0 / 1.0 = 4.0，fill = 4004.0
    assert trades[0].price == 4004.0
    assert order.status == OrderStatus.FILLED


def test_ratio_slippage_short():
    """ratio 模式：卖出成交价 = open - open × slip_ratio。"""
    broker = _make_broker(slip_mode="ratio", slip_ratio=0.001, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = _make_order(direction=Direction.SHORT, order_id="O000011")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    assert trades[0].price == 3996.0
    assert order.status == OrderStatus.FILLED


def test_ratio_slippage_tick_alignment():
    """ratio 模式：滑点价对齐 tick（tick=0.5，open=4000，ratio=0.001 → ticks=8.0）。"""
    broker = _make_broker(slip_mode="ratio", slip_ratio=0.001, min_tick=0.5)
    broker.contracts["rb2401"] = _make_contract(tick=0.5)
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = _make_order(direction=Direction.LONG, order_id="O000012")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # slip_price = 4.0，ticks = 4.0 / 0.5 = 8.0，fill = 4000 + 8.0 × 0.5 = 4004.0
    assert trades[0].price == 4004.0


def test_ratio_slippage_invalid_open_falls_back_to_fixed():
    """ratio 模式：bar.open 为 NaN/None/非正时回落 fixed 滑点（slippage=2.0）。"""
    broker = _make_broker(slip_mode="ratio", slip_ratio=0.001, slippage=2.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bar = _make_bar(open_=float("nan"), prev_settle=4000.0)
    order = _make_order(direction=Direction.LONG, order_id="O000013")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # 回落 fixed：fill = 4000 + 2.0 × 1.0 = 4002.0
    assert trades[0].price == 4002.0


# ---------------------------------------------------------------------------
# atr 模式
# ---------------------------------------------------------------------------

def _feed_history(broker, symbol, bars):
    """给 broker 喂入历史 bar，构建 ATR 历史（不触发撮合）。"""
    for b in bars:
        broker._history_closes.setdefault(symbol, []).append(float(b.close))
        broker._history_highs.setdefault(symbol, []).append(float(b.high))
        broker._history_lows.setdefault(symbol, []).append(float(b.low))


def test_atr_slippage_with_sufficient_history():
    """atr 模式：历史充足时按 k × ATR / close × 100 计算滑点 tick，成交价 ≥ open。"""
    broker = _make_broker(slip_mode="atr", slip_atr_k=0.5, atr_window=14, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bars = []
    for i in range(15):
        o = 4000.0 + i
        bars.append(_make_bar(open_=o, high=o + 10, low=o - 10, close=o,
                              dt=datetime(2024, 1, 2, 10, 0, i)))
    _feed_history(broker, "rb2401", bars)

    bar = _make_bar(open_=4015.0, close=4015.0, prev_settle=4014.0,
                    dt=datetime(2024, 1, 3, 10, 0, 0))
    order = _make_order(direction=Direction.LONG, order_id="O000020")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    assert order.status == OrderStatus.FILLED
    # atr 滑点向不利方向，买入 fill ≥ open
    assert trades[0].price >= bar.open


def test_atr_slippage_insufficient_history_falls_back_to_fixed():
    """atr 模式：历史不足（无 TR 可计算）时回落 fixed 滑点。"""
    broker = _make_broker(slip_mode="atr", slip_atr_k=0.5, atr_window=14,
                          slippage=3.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    # 不喂任何历史 bar → trs 为空 → 回落 fixed
    bar = _make_bar(open_=4010.0, close=4010.0, prev_settle=4005.0,
                    dt=datetime(2024, 1, 3, 10, 0, 0))
    order = _make_order(direction=Direction.LONG, order_id="O000021")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # 回落 fixed：fill = 4010 + 3.0 × 1.0 = 4013.0
    assert trades[0].price == 4013.0


def test_atr_slippage_invalid_close_falls_back_to_fixed():
    """atr 模式：bar.close 为 NaN/非正时回落 fixed 滑点。"""
    broker = _make_broker(slip_mode="atr", slip_atr_k=0.5, atr_window=14,
                          slippage=2.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bars = []
    for i in range(15):
        o = 4000.0 + i
        bars.append(_make_bar(open_=o, high=o + 10, low=o - 10, close=o,
                              dt=datetime(2024, 1, 2, 10, 0, i)))
    _feed_history(broker, "rb2401", bars)

    bar = _make_bar(open_=4015.0, close=float("nan"), prev_settle=4014.0,
                    dt=datetime(2024, 1, 3, 10, 0, 0))
    order = _make_order(direction=Direction.LONG, order_id="O000022")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # 回落 fixed：fill = 4015 + 2.0 × 1.0 = 4017.0
    assert trades[0].price == 4017.0


def test_atr_slippage_zero_atr_k_falls_back_to_fixed():
    """atr 模式：slip_atr_k <= 0 时回落 fixed 滑点。"""
    broker = _make_broker(slip_mode="atr", slip_atr_k=0.0, slippage=2.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = _make_order(direction=Direction.LONG, order_id="O000023")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    assert trades[0].price == 4002.0


def test_atr_mode_respects_limit_up():
    """atr 模式下涨停拦截仍然生效。"""
    broker = _make_broker(slip_mode="atr", slip_atr_k=0.5, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract(tick=1.0)
    bar = _make_bar(open_=4160.0, close=4160.0, prev_settle=4000.0)
    order = _make_order(direction=Direction.LONG, order_id="O000024")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED
    assert "涨停" in order.reject_reason


# ---------------------------------------------------------------------------
# 未知合约回落默认 tick
# ---------------------------------------------------------------------------

def test_slip_mode_unknown_contract_uses_default_tick():
    """未知合约时回落默认 min_tick（bar 与 order 同品种）。"""
    broker = _make_broker(slip_mode="ratio", slip_ratio=0.001, min_tick=2.0)
    bar = _make_bar(symbol="unknown", open_=4000.0, prev_settle=4000.0)
    order = _make_order(symbol="unknown", direction=Direction.LONG, order_id="O000030")
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    # tick=2.0，slip_price=4.0，ticks=4.0/2.0=2.0，fill=4000+2.0×2.0=4004.0
    assert trades[0].price == 4004.0
