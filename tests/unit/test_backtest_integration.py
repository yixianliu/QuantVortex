"""回测层集成测试：TradingEngine → BacktestBroker → Portfolio → RiskManager 全链路。

验证期货专属规则：
    - 委托在下一根 bar 开盘价撮合（杜绝未来函数）
    - 差异化手续费：开仓 / 平昨 / 平今 三种费率
    - 滑点三模式：fixed / ratio / atr
    - 涨跌停方向拦截（基于 prev_settle × (1 ± 幅度)）
    - 保证金占用与风险度（used_margin / equity）
    - compute_metrics 绩效指标输出
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from futures_quant.backtest.backtester import compute_metrics
from futures_quant.backtest.roll_cost import RollParams, roll_cost_commission
from futures_quant.broker.backtest_broker import BacktestBroker
from futures_quant.config.settings import Config
from futures_quant.core.engine import TradingEngine
from futures_quant.core.types import Bar, Direction, Offset, OrderType, Trade


# ---------------------------------------------------------------------------
# 辅助构造器
# ---------------------------------------------------------------------------

def _make_config() -> Config:
    """构建宽松风控的回测配置，避免误触发风控拦截。"""
    cfg = Config()
    cfg.account.initial_capital = 1_000_000.0
    cfg.account.margin_rate = 0.10
    cfg.account.commission_per_lot = 3.0
    cfg.account.multiplier = 10.0
    cfg.account.close_today_ratio = 0.5
    cfg.backtest.slip_mode = "fixed"
    cfg.backtest.slippage = 1.0
    cfg.backtest.limit_up_pct = 0.04
    cfg.backtest.limit_down_pct = 0.04
    cfg.backtest.pending_expire_bars = 5
    cfg.risk.max_order_qty = 100
    cfg.risk.max_position_per_symbol = 50
    cfg.risk.max_drawdown = 0.50
    cfg.risk.max_daily_loss = 100_000.0
    cfg.risk.margin_halt_ratio = 0.95
    cfg.risk.margin_warn_ratio = 0.80
    cfg.risk.non_trading_hours_block = False
    return cfg


def _make_contract(symbol: str = "rb2401") -> MagicMock:
    """构建模拟合约对象（带全部期货规格字段）。"""
    c = MagicMock()
    c.symbol = symbol
    c.margin_rate = 0.10
    c.multiplier = 10.0
    c.commission_per_lot = 3.0
    c.close_today_commission_ratio = 0.5  # 平今仓手续费 5 折（T+0 期货优惠）
    c.min_price_tick = 1.0
    c.delivery_date = None
    c.trading_hours = [["09:00", "15:00"]]
    return c


def _make_bar(
    symbol: str = "rb2401",
    close: float = 4000.0,
    dt: datetime | None = None,
    prev_settle: float | None = None,
    open: float | None = None,
    high: float | None = None,
    low: float | None = None,
) -> Bar:
    """构建测试用 Bar。

    prev_settle 默认等于 close，使涨跌停判定可通过；测试涨跌停拦截时
    可显式传入 prev_settle 制造开盘即封板的场景。

    open/high/low 缺省时由 close 派生（open=close-10，high=low=close+10/close-10）。
    """
    if dt is None:
        dt = datetime(2024, 1, 2, 10, 0, 0)
    if prev_settle is None:
        prev_settle = close
    o = close - 10 if open is None else open
    h = close + 10 if high is None else high
    lo = close - 10 if low is None else low
    return Bar(
        symbol=symbol,
        datetime=dt,
        open=o,
        high=h,
        low=lo,
        close=close,
        volume=1000,
        open_interest=500,
        prev_settle=prev_settle,
    )


def _make_engine() -> TradingEngine:
    """构建并启动回测模式 TradingEngine（风控已 Mock，避免误拦截）。"""
    cfg = _make_config()
    eng = TradingEngine(config=cfg, mode="backtest")
    eng.add_contract(_make_contract())
    eng.risk.check_order = MagicMock(return_value=(True, ""))
    return eng


# ===========================================================================
# 1. 逐 bar 撮合与防未来函数
# ===========================================================================

def test_bar_n_order_fills_at_bar_n1_open():
    """防未来函数：bar N 发单，bar N+1 开盘价撮合，bar N 内不成交。

    买方向（LONG）在 bar N+1 开盘 3990 情况下，slippage 1 tick → 成交价 3991。
    """
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0, dt=base + timedelta(days=i)) for i in range(3)
    ]
    # bar 0：先驱动 bar 0（建立基准状态，无委托），不发单
    eng.process_bar(bars[0])
    # bar 0 收盘后发单（委托进入 pending，bar 0 内不成交）
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    assert eng.get_position("rb2401") == (0, 0), "发单后、撮合前不应有持仓"

    # bar 1 开盘 3990 撮合 → 买方向不利，价格 +1 tick = 3991，持仓建立
    eng.process_bar(bars[1])
    assert eng.get_position("rb2401") == (10, 0), "bar N+1 开盘价撮合成交"

    # 验证成交价：open(3990) + slippage(1) × tick(1) = 3991
    fill_trade = eng.trades_log[-1]
    assert fill_trade.price == 3991.0, f"期望 3991，实际 {fill_trade.price}"


# ===========================================================================
# 2. 完整链路：开多→平多、开空→平空
# ===========================================================================

def test_long_then_close_full_chain():
    """多 bar 完整链路：开多 → 持仓 → 平多，验证持仓、已实现盈亏、权益曲线。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 + i * 100, dt=base + timedelta(days=i)) for i in range(5)
    ]

    # bar 0：开多 10 手，bar 1 开盘价 4090 撮合（买方向不利 +1 tick → 4091）
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    assert eng.get_position("rb2401") == (10, 0)

    # bar 1：持仓不变
    eng.process_bar(bars[1])
    assert eng.get_position("rb2401") == (10, 0)

    # bar 2：平多 10 手，bar 3 开盘价 4290 撮合（卖方向不利 -1 tick → 4289）
    eng.send_order("rb2401", Direction.SHORT, Offset.CLOSE, 10, limit_price=4200.0)
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 0
    assert pos_short == 0

    # 已实现盈亏：(4289 - 4091) × 10 × 10 = 19800 元
    summary = eng.portfolio.summary()
    assert summary["equity"] > 0
    assert summary["realized_pnl"] == pytest.approx(19800.0, abs=1.0)
    assert len(eng.equity_curve) == 3
    assert all(eq > 0 for _, eq, _ in eng.equity_curve)
    assert len(eng.trades_log) >= 2


def test_short_then_cover_full_chain():
    """开空 → 价下跌 → 平空，验证空头盈亏与持仓清零。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 - i * 100, dt=base + timedelta(days=i)) for i in range(4)
    ]

    # bar 0：开空 10 手，bar 1 开盘价 3890 撮合（卖方向不利 -1 tick → 3889）
    eng.send_order("rb2401", Direction.SHORT, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_short == 10

    # bar 2：买入平空，bar 3 开盘价 3690 撮合（买方向不利 +1 tick → 3691）
    eng.send_order("rb2401", Direction.LONG, Offset.CLOSE, 10, limit_price=3500.0)
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_short == 0

    summary = eng.portfolio.summary()
    assert summary["equity"] > 0
    assert summary["realized_pnl"] != 0.0
    # 空头盈亏：(3889 - 3691) × 10 × 10 = 19800 元
    assert summary["realized_pnl"] == pytest.approx(19800.0, abs=1.0)


# ===========================================================================
# 3. 差异化手续费：开仓 / 平昨 / 平今
# ===========================================================================

def test_commission_open_vs_close_today():
    """差异化手续费：平今仓费率 = 开仓费 × close_today_commission_ratio（0.5 折）。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 + i * 100, dt=base + timedelta(days=i)) for i in range(3)
    ]

    # bar 0：开多 10 手 → bar 1 撮合，开仓手续费 = 10 × 3.0 = 30 元
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])

    # bar 1：平今仓（同日开仓，同日平仓）→ bar 2 撮合，平今手续费 = 10 × 3.0 × 0.5 = 15 元
    eng.send_order("rb2401", Direction.SHORT, Offset.CLOSE_TODAY, 10, limit_price=4200.0)
    eng.process_bar(bars[1])

    open_trade = eng.trades_log[0]
    close_trade = eng.trades_log[1]
    assert open_trade.commission == pytest.approx(30.0)
    assert close_trade.commission == pytest.approx(15.0)
    assert close_trade.offset == Offset.CLOSE_TODAY

    summary = eng.portfolio.summary()
    assert summary["total_commission"] == pytest.approx(45.0)


def test_commission_open_vs_close_yesterday():
    """平昨仓手续费 = 开仓费（ratio=1.0），与平今仓区分。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 + i * 100, dt=base + timedelta(days=i)) for i in range(3)
    ]

    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])

    # 平昨仓：使用 Offset.CLOSE_YESTERDAY，手续费不打折 = 10 × 3.0 = 30 元
    eng.send_order("rb2401", Direction.SHORT, Offset.CLOSE_YESTERDAY, 10, limit_price=4200.0)
    eng.process_bar(bars[1])

    open_trade = eng.trades_log[0]
    close_trade = eng.trades_log[1]
    assert open_trade.commission == pytest.approx(30.0)
    assert close_trade.commission == pytest.approx(30.0)
    assert close_trade.offset == Offset.CLOSE_YESTERDAY


# ===========================================================================
# 4. 滑点三模式：fixed / ratio / atr
# ===========================================================================

def test_slip_mode_fixed():
    """fixed 滑点：成交价 = 开盘价 ± slippage × min_tick。"""
    broker = BacktestBroker(slippage=2.0, min_tick=1.0, contracts={"rb2401": _make_contract()})
    bar = _make_bar(close=4000.0, prev_settle=4000.0)

    order_long = MagicMock()
    order_long.symbol = "rb2401"
    order_long.direction = Direction.LONG
    order_long.offset = Offset.OPEN
    order_long.quantity = 10
    order_long.order_type = OrderType.MARKET
    order_long.limit_price = None
    order_long.order_id = "t1"

    order_short = MagicMock()
    order_short.symbol = "rb2401"
    order_short.direction = Direction.SHORT
    order_short.offset = Offset.OPEN
    order_short.quantity = 10
    order_short.order_type = OrderType.MARKET
    order_short.limit_price = None
    order_short.order_id = "t2"

    broker.submit(order_long)
    broker.submit(order_short)
    trades = broker.match(bar)

    long_fill = [t for t in trades if t.direction == Direction.LONG][0]
    short_fill = [t for t in trades if t.direction == Direction.SHORT][0]
    # open = 3990，slippage=2 tick → LONG 填 3992，SHORT 填 3988
    assert long_fill.price == 3992.0
    assert short_fill.price == 3988.0


def test_slip_mode_ratio():
    """ratio 滑点：成交价 = 开盘价 × (1 ± slip_ratio)。"""
    broker = BacktestBroker(
        slip_mode="ratio", slip_ratio=0.001, min_tick=1.0, contracts={"rb2401": _make_contract()}
    )
    bar = _make_bar(close=4000.0, prev_settle=4000.0)  # open = 3990

    order_long = MagicMock()
    order_long.symbol = "rb2401"
    order_long.direction = Direction.LONG
    order_long.offset = Offset.OPEN
    order_long.quantity = 10
    order_long.order_type = OrderType.MARKET
    order_long.limit_price = None
    order_long.order_id = "t1"

    broker.submit(order_long)
    trades = broker.match(bar)
    fill = trades[0]
    # 3990 × (1 + 0.001) = 3993.99，对齐 tick 后约 3994
    assert fill.price == pytest.approx(3994.0, abs=1.0)


def test_slip_mode_atr():
    """atr 滑点：基于历史 TR 均值自适应，成交价 ≥ open ± 1 tick。"""
    broker = BacktestBroker(
        slip_mode="atr", slip_atr_k=0.5, atr_window=5,
        min_tick=1.0, contracts={"rb2401": _make_contract()},
    )
    # 先喂入若干 bar 建立 ATR 历史
    base = datetime(2024, 1, 2, 10, 0, 0)
    hist_bars = [
        _make_bar(close=4000.0 + i * 50, dt=base + timedelta(days=i), prev_settle=4000.0)
        for i in range(10)
    ]
    for hb in hist_bars:
        broker.match(hb)

    # 新 bar：open=3990，ATR 约 50，slip_ticks = 0.5 × 50/4000 × 100 ≈ 0.625 → floor 1
    bar = _make_bar(close=4500.0, dt=base + timedelta(days=10), prev_settle=4500.0)  # open=4490

    order_long = MagicMock()
    order_long.symbol = "rb2401"
    order_long.direction = Direction.LONG
    order_long.offset = Offset.OPEN
    order_long.quantity = 10
    order_long.order_type = OrderType.MARKET
    order_long.limit_price = None
    order_long.order_id = "t1"

    broker.submit(order_long)
    trades = broker.match(bar)
    fill = trades[0]
    # slip_ticks ≥ 1，买方向不利 → fill ≥ open + 1 tick = 4491
    assert fill.price >= 4491.0


# ===========================================================================
# 5. 涨跌停方向拦截
# ===========================================================================

def test_limit_up_rejects_buy_allows_sell():
    """涨停：开盘价 ≥ prev_settle × (1+up_pct)，买入方向拒单，卖出方向成交。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)

    # 建立 10 手多头：bar0 驱动后发单，bar1 开盘 3990 撮合成交（未封板）
    eng.process_bar(_make_bar(close=4000.0, dt=base + timedelta(days=0), prev_settle=4000.0))
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(_make_bar(close=4000.0, dt=base + timedelta(days=1), prev_settle=4000.0))
    assert eng.get_position("rb2401") == (10, 0), "未封板买单应成交"

    # 构造涨停 bar：open=4992 ≥ prev_settle(4800)×1.04=4992 → 开盘即封板
    limit_up_bar = _make_bar(
        close=5000.0, dt=base + timedelta(days=2), open=4992.0, high=5000.0,
        low=4900.0, prev_settle=4800.0,
    )
    # 同一根 pending：买单（开多）+ 卖单（开空）
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 5, limit_price=5000.0)
    eng.send_order("rb2401", Direction.SHORT, Offset.OPEN, 5, limit_price=4000.0)
    eng.process_bar(limit_up_bar)

    # 涨停时买入方向被拒（持仓不变），卖出方向可成交（建立空头）
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 10, "涨停买入方向应被拒单，多头持仓保留"
    assert pos_short == 5, "涨停时卖出方向可成交，建立空头"


def test_limit_down_rejects_sell_allows_buy():
    """跌停：开盘价 ≤ prev_settle × (1-down_pct)，卖出方向拒单，买入方向成交。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)

    # 建立 10 手多头：bar0 驱动后发单，bar1 开盘 3990 撮合成交（未封板）
    eng.process_bar(_make_bar(close=4000.0, dt=base + timedelta(days=0), prev_settle=4000.0))
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(_make_bar(close=4000.0, dt=base + timedelta(days=1), prev_settle=4000.0))
    assert eng.get_position("rb2401") == (10, 0), "未封板买单应成交"

    # 构造跌停 bar：open=3830 ≤ prev_settle(4000)×0.96=3840 → 开盘即跌停
    limit_down_bar = _make_bar(
        close=3800.0, dt=base + timedelta(days=2), open=3830.0, high=3900.0,
        low=3700.0, prev_settle=4000.0,
    )
    # 同一根 pending：卖单（平多）+ 买单（开多）
    eng.send_order("rb2401", Direction.SHORT, Offset.CLOSE, 10, limit_price=3800.0)
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 5, limit_price=3600.0)
    eng.process_bar(limit_down_bar)

    # 跌停时卖出方向（平多）被拒单（持仓保留），买入方向可成交（加仓）
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 15, "跌停时买入方向可成交（加仓 5 手）"
    assert pos_short == 0, "跌停卖出方向应被拒单，不应建立空头"


# ===========================================================================
# 6. 保证金占用与风险度
# ===========================================================================

def test_portfolio_margin_and_risk_degree():
    """持仓建立后，used_margin > 0，risk_degree = used_margin/equity 在合理区间。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 + i * 100, dt=base + timedelta(days=i)) for i in range(2)
    ]

    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    eng.process_bar(bars[1])

    summary = eng.portfolio.summary()
    # 用 10 手 × ~4091 × 10 × 10% ≈ 40910 保证金，权益约 100 万，风险度 ≈ 0.04
    assert summary["used_margin"] > 0
    assert 0 < summary["risk_degree"] < 1.0
    assert summary["position_count"] >= 1
    assert summary["equity"] > 0
    assert summary["available"] >= 0


# ===========================================================================
# 7. compute_metrics 绩效指标
# ===========================================================================

def test_compute_metrics_output():
    """compute_metrics 返回包含收益/风险/交易/资金四大类指标。"""
    base = datetime(2024, 1, 2, 10, 0, 0)
    equity_curve = [
        (base + timedelta(days=i), 1_000_000.0 + i * 1000.0, 900_000.0 + i * 1000.0)
        for i in range(10)
    ]
    trades = [
        Trade(
            symbol="rb2401", direction=Direction.LONG, offset=Offset.CLOSE,
            quantity=10, price=4100.0, datetime=base + timedelta(days=5),
            commission=30.0, pnl=1000.0, multiplier=10.0,
        ),
        Trade(
            symbol="rb2401", direction=Direction.SHORT, offset=Offset.CLOSE,
            quantity=10, price=3900.0, datetime=base + timedelta(days=7),
            commission=30.0, pnl=-500.0, multiplier=10.0,
        ),
    ]

    metrics = compute_metrics(equity_curve, trades)
    assert metrics["start_equity"] == 1_000_000.0
    assert metrics["end_equity"] == 1_009_000.0
    assert metrics["total_return"] == pytest.approx(0.009)
    assert metrics["max_drawdown"] == 0.0
    assert metrics["win_rate"] == pytest.approx(0.5)
    assert metrics["num_fills"] == 2
    assert metrics["num_closing_trades"] == 2
    assert metrics["long_opens"] == 0
    assert metrics["short_opens"] == 0


def test_compute_metrics_empty():
    """空权益曲线返回空 dict。"""
    assert compute_metrics([], []) == {}


# ===========================================================================
# 8. 移仓换月成本
# ===========================================================================

def test_roll_cost_commission():
    """roll_cost_commission 计算换月手续费（平旧 + 开新双边）。"""
    params = RollParams(
        commission_per_lot=3.0,
        multiplier=10,
    )
    # 平 10 手 + 开 10 手 = 20 手 × 3.0 = 60 元
    cost = roll_cost_commission(10, params)
    assert cost == pytest.approx(60.0)


# ===========================================================================
# 9. 多品种并行与风控熔断
# ===========================================================================

def test_multi_symbol_independent():
    """两个品种并行持仓，portfolio 记账独立且互不干扰。"""
    eng = _make_engine()
    eng.add_contract(_make_contract(symbol="cu2401"))
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars_rb = [
        _make_bar(symbol="rb2401", close=4000.0 + i * 100, dt=base + timedelta(days=i))
        for i in range(3)
    ]
    bars_cu = [
        _make_bar(symbol="cu2401", close=70000.0 + i * 1000, dt=base + timedelta(days=i))
        for i in range(3)
    ]

    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 5, limit_price=4000.0)
    eng.send_order("cu2401", Direction.LONG, Offset.OPEN, 3, limit_price=70000.0)

    for br, bc in zip(bars_rb, bars_cu):
        eng.process_bar(br)
        eng.process_bar(bc)

    assert eng.get_position("rb2401") == (5, 0)
    assert eng.get_position("cu2401") == (3, 0)

    summary = eng.portfolio.summary()
    assert summary["position_count"] == 2
    assert summary["used_margin"] > 0
    assert summary["equity"] > 0


def test_risk_halt_flattens_position():
    """风控 halted=True 后，process_bar 触发 flatten_all，持仓被强平。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 + i * 100, dt=base + timedelta(days=i)) for i in range(4)
    ]

    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    assert eng.get_position("rb2401") == (10, 0)

    # 模拟风控触发
    eng.risk.on_new_bar = MagicMock(return_value=["max_drawdown"])
    eng.risk.halted = True
    eng.process_bar(bars[1])

    # bar 2：flatten_all 发出的平仓单在 bar 2 开盘价撮合
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 0, "风控触发后应强平持仓"

    assert len(eng.equity_curve) == 3
    assert all(eq > 0 for _, eq, _ in eng.equity_curve)
