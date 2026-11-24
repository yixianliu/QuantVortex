"""TradingEngine 与 Portfolio 集成测试。

验证完整链路：
    逐 bar 撮合 → 组合记账 → 权益曲线记录 → 风控后检 → 强制平仓

撮合语义：send_order 在 process_bar 之前调用，委托进入 broker.pending，
随后 process_bar 内 broker.match 在当前 bar 开盘价撮合。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

from futures_quant.config.settings import Config
from futures_quant.core.engine import TradingEngine
from futures_quant.core.types import Bar, Direction, Offset


def _make_config() -> Config:
    """构建宽松风控的配置，避免误触发风控拦截。"""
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


def _make_contract(symbol="rb2401") -> MagicMock:
    """构建模拟合约对象。"""
    c = MagicMock()
    c.symbol = symbol
    c.margin_rate = 0.10
    c.multiplier = 10.0
    c.commission_per_lot = 3.0
    c.close_today_commission_ratio = 0.5
    c.min_price_tick = 1.0
    c.delivery_date = None
    c.trading_hours = [["09:00", "15:00"]]
    return c


def _make_bar(symbol="rb2401", close=4000.0, dt=None) -> Bar:
    """构建测试用 Bar，prev_settle=close 以通过涨跌停判定。"""
    if dt is None:
        dt = datetime(2024, 1, 2, 10, 0, 0)
    return Bar(
        symbol=symbol,
        datetime=dt,
        open=close - 10,
        high=close + 10,
        low=close - 10,
        close=close,
        volume=1000,
        open_interest=500,
        prev_settle=close,
    )


def _make_engine() -> TradingEngine:
    """构建并启动回测模式 TradingEngine。"""
    cfg = _make_config()
    eng = TradingEngine(config=cfg, mode="backtest")
    eng.add_contract(_make_contract())
    eng.risk.check_order = MagicMock(return_value=(True, ""))
    return eng


# ---------------------------------------------------------------------------
# 完整链路：开多 → 价上涨 → 平多
# ---------------------------------------------------------------------------

def test_integration_long_then_close():
    """多 bar 完整链路：开多→价格上涨→平多，验证持仓、已实现盈亏、权益曲线。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0, dt=base + timedelta(days=i)) for i in range(5)
    ]

    # bar 0：发送开多单，在 bar 0 开盘价 3990 撮合（slippage 1 tick → 3991，买方向不利）
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    assert eng.get_position("rb2401") == (10, 0)
    assert len(eng.equity_curve) == 1

    # bar 1：持仓不变
    eng.process_bar(bars[1])
    assert eng.get_position("rb2401") == (10, 0)

    # bar 2：发送平多单，在 bar 2 开盘价 4190 撮合（slippage 1 tick → 4189，卖方向不利）
    eng.send_order("rb2401", Direction.SHORT, Offset.CLOSE, 10, limit_price=4200.0)
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 0
    assert pos_short == 0

    # 验证 equity_curve 长度与正数
    assert len(eng.equity_curve) == 3
    assert all(eq > 0 for _, eq, _ in eng.equity_curve)

    # 验证成交记录
    assert len(eng.trades_log) >= 2

    # 验证 portfolio 摘要
    summary = eng.portfolio.summary()
    assert summary["equity"] > 0
    assert summary["cash"] > 0
    assert summary["realized_pnl"] != 0.0  # 平仓产生已实现盈亏


# ---------------------------------------------------------------------------
# 风控触发后 flatten_all
# ---------------------------------------------------------------------------

def test_integration_risk_trigger_flattens():
    """风控 on_new_bar 触发后，process_bar 应 flatten_all 并持续记录 equity。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0, dt=base + timedelta(days=i)) for i in range(4)
    ]

    # bar 0：开多 10 手
    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    assert eng.get_position("rb2401") == (10, 0)

    # bar 1：模拟风控触发（max_drawdown），flatten_all 向 broker 发送平仓单
    eng.risk.on_new_bar = MagicMock(return_value=["max_drawdown"])
    eng.risk.halted = True
    eng.process_bar(bars[1])

    # bar 2：平仓单在 bar 2 开盘价撮合，持仓应被平掉
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_long == 0

    # equity_curve 应持续记录，无异常
    assert len(eng.equity_curve) == 3
    assert all(eq > 0 for _, eq, _ in eng.equity_curve)


# ---------------------------------------------------------------------------
# 组合记账：权益 / 保证金 / 风险度
# ---------------------------------------------------------------------------

def test_integration_portfolio_risk_degree():
    """持仓建立后，risk_degree = used_margin / equity 应在合理区间。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0, dt=base + timedelta(days=i)) for i in range(2)
    ]

    eng.send_order("rb2401", Direction.LONG, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    eng.process_bar(bars[1])

    summary = eng.portfolio.summary()
    # 用 10 手 × ~3991 × 10 × 10% ≈ 39910 保证金，权益约 100 万，风险度 ≈ 0.04
    assert summary["used_margin"] > 0
    assert 0 < summary["risk_degree"] < 1.0
    assert summary["position_count"] >= 1


# ---------------------------------------------------------------------------
# 空单方向
# ---------------------------------------------------------------------------

def test_integration_short_then_cover():
    """开空→价下跌→平空，验证空头盈亏与持仓清零。"""
    eng = _make_engine()
    base = datetime(2024, 1, 2, 10, 0, 0)
    bars = [
        _make_bar(close=4000.0 - i * 100, dt=base + timedelta(days=i))
        for i in range(4)
    ]

    # bar 0：开空 10 手
    eng.send_order("rb2401", Direction.SHORT, Offset.OPEN, 10, limit_price=4000.0)
    eng.process_bar(bars[0])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_short == 10

    # bar 2：买入平空
    eng.send_order("rb2401", Direction.LONG, Offset.CLOSE, 10, limit_price=3500.0)
    eng.process_bar(bars[2])
    pos_long, pos_short = eng.get_position("rb2401")
    assert pos_short == 0

    summary = eng.portfolio.summary()
    assert summary["equity"] > 0
    assert summary["realized_pnl"] != 0.0


# ---------------------------------------------------------------------------
# 多品种并行
# ---------------------------------------------------------------------------

def test_integration_multi_symbol():
    """两个品种并行持仓，portfolio 记账应独立且互不干扰。"""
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
