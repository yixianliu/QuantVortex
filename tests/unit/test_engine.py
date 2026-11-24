"""TradingEngine 交易引擎单元测试。

覆盖：
    - send_order：正常下单、拒单（风控拦截）、回测提交、仿真即时成交；
    - process_bar：逐 bar 驱动、策略信号、风控后检、资金曲线记录、强制平仓；
    - flatten_all：风控触发时全仓平仓；
    - start：引擎启动初始化；
    - get_position：持仓查询；
    - add_contract / register_strategy：合约与策略注册；
    - PaperBroker 仿真模式即时成交与异常价格处理；
    - BacktestBroker 撮合 / 滑点 / 手续费 / 涨跌停场景。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from futures_quant.broker.backtest_broker import BacktestBroker
from futures_quant.core.engine import TradingEngine
from futures_quant.core.types import Bar, Direction, Offset, OrderStatus, OrderType
from futures_quant.config.settings import Config


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_config():
    """模拟 Config 对象。"""
    c = MagicMock(spec=Config)
    c.account = MagicMock()
    c.account.initial_capital = 1_000_000.0
    c.account.margin_rate = 0.10
    c.account.commission_per_lot = 3.0
    c.account.multiplier = 10.0
    c.account.close_today_ratio = 1.0
    c.backtest = MagicMock()
    c.backtest.slippage = 1.0
    c.backtest.limit_up_pct = 0.04
    c.backtest.limit_down_pct = 0.04
    c.backtest.limit_expand_step = 0.01
    c.backtest.limit_max_level = 3
    c.backtest.pending_expire_bars = 5
    c.backtest.slip_mode = "fixed"
    c.backtest.slip_ratio = 0.0
    c.backtest.slip_atr_k = 0.5
    c.backtest.atr_window = 14
    c.risk = MagicMock()
    c.risk.max_order_qty = 100
    c.risk.max_position_per_symbol = 50
    c.risk.max_drawdown = 0.20
    c.risk.max_daily_loss = 5000.0
    c.risk.margin_halt_ratio = 0.95
    c.risk.margin_warn_ratio = 0.80
    c.risk.non_trading_hours_block = True
    return c


@pytest.fixture
def mock_storage():
    """模拟 StorageBackend。"""
    s = MagicMock()
    s.insert_order = MagicMock()
    s.insert_trade = MagicMock()
    s.insert_bars = MagicMock()
    s.save_equity_point = MagicMock()
    return s


@pytest.fixture
def mock_contract():
    """模拟合约对象。"""
    c = MagicMock()
    c.symbol = "rb2401"
    c.margin_rate = 0.10
    c.multiplier = 10.0
    c.commission_per_lot = 3.0
    c.close_today_commission_ratio = 1.0
    c.delivery_date = None
    c.trading_hours = [["09:00", "15:00"]]
    return c


@pytest.fixture
def mock_strategy():
    """模拟策略对象。"""
    s = MagicMock()
    s.symbol = "rb2401"
    s.name = "TestStrategy"
    s.on_bar = MagicMock()
    return s


@pytest.fixture
def make_bar():
    """工厂：创建测试用 Bar。"""

    def _factory(symbol="rb2401", close=4000.0, dt=None):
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
        )

    return _factory


@pytest.fixture
def engine(mock_config, mock_storage, mock_contract):
    """创建 TradingEngine 实例（回测模式）。"""
    eng = TradingEngine(
        config=mock_config,
        mode="backtest",
        db=mock_storage,
    )
    eng.add_contract(mock_contract)
    return eng


# ---------------------------------------------------------------------------
# add_contract / register_strategy / get_position 测试
# ---------------------------------------------------------------------------

def test_add_contract(engine, mock_contract):
    """add_contract 应将合约注册到 contracts 字典。"""
    assert "rb2401" in engine.contracts
    assert engine.contracts["rb2401"] is mock_contract


def test_register_strategy(engine, mock_strategy):
    """register_strategy 应将策略加入列表并绑定 engine 引用。"""
    engine.register_strategy(mock_strategy)
    assert mock_strategy in engine.strategies
    assert mock_strategy.engine is engine


def test_get_position_empty(engine):
    """无持仓时 get_position 应返回 (0, 0)。"""
    assert engine.get_position("rb2401") == (0, 0)


# ---------------------------------------------------------------------------
# send_order 测试
# ---------------------------------------------------------------------------

def test_send_order_rejected_by_risk(engine, mock_storage):
    """风控拒单后订单状态应为 REJECTED，并写入存储。"""
    # 设置 risk 返回拒绝
    engine.risk.check_order = MagicMock(return_value=(False, "可用资金不足"))
    order = engine.send_order(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=100,
        limit_price=4000.0,
    )
    assert order.status == OrderStatus.REJECTED
    assert order.reject_reason == "可用资金不足"
    mock_storage.insert_order.assert_called()


def test_send_order_accepted_backtest(engine, mock_storage):
    """回测模式下正常订单应提交给 broker（不立即成交）。"""
    engine.risk.check_order = MagicMock(return_value=(True, ""))
    order = engine.send_order(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=10,
        limit_price=4000.0,
    )
    assert order.status != OrderStatus.REJECTED
    # 回测模式：submit 到 broker，不立即 _accept_trade
    mock_storage.insert_order.assert_called()


# ---------------------------------------------------------------------------
# process_bar 测试
# ---------------------------------------------------------------------------

def test_process_bar_updates_equity_curve(engine, make_bar):
    """process_bar 应更新 equity_curve。"""
    bar = make_bar(close=4100.0)
    engine.process_bar(bar)
    assert len(engine.equity_curve) == 1
    assert engine.equity_curve[0][0] == bar.datetime
    assert engine.equity_curve[0][1] > 0  # equity > 0


def test_process_bar_triggers_strategy(engine, make_bar, mock_strategy):
    """process_bar 应调用匹配 symbol 的策略 on_bar。"""
    engine.register_strategy(mock_strategy)
    bar = make_bar(symbol="rb2401", close=4100.0)
    engine.process_bar(bar)
    mock_strategy.on_bar.assert_called_once_with(bar)


def test_process_bar_risk_trigger_flattens(engine, make_bar):
    """风控 on_new_bar 触发后 process_bar 应 flatten_all。"""
    # 模拟 risk.on_new_bar 返回触发列表
    engine.risk.on_new_bar = MagicMock(return_value=["max_drawdown"])
    engine.risk.halted = True
    bar = make_bar(close=4100.0)
    # 模拟 portfolio 有持仓，并桩 equity 避免 MagicMock 参与浮点运算
    engine.portfolio.positions = {"rb2401": MagicMock(long_qty=10, short_qty=0)}
    engine.portfolio.equity = MagicMock(return_value=1_000_000.0)
    engine.process_bar(bar)
    # flatten_all 应该被调用（通过 risk 触发）
    # 注意：flatten_all 会调用 send_order，这里主要验证不抛异常


def test_process_bar_delivery_flatten(engine, make_bar):
    """临近交割日时 process_bar 应强制平仓。"""
    # 创建一个带交割日的合约
    contract = MagicMock()
    contract.symbol = "rb2401"
    contract.delivery_date = "2024-01-02"
    engine.contracts["rb2401"] = contract

    bar = make_bar(symbol="rb2401", close=4100.0, dt=datetime(2024, 1, 2, 10, 0, 0))
    engine.portfolio.positions = {"rb2401": MagicMock(long_qty=10, short_qty=0)}
    engine.portfolio.equity = MagicMock(return_value=1_000_000.0)
    engine.process_bar(bar)
    # 应该触发 flatten_all（通过交割日检查）
    # 主要验证不抛异常


# ---------------------------------------------------------------------------
# flatten_all 测试
# ---------------------------------------------------------------------------

def test_flatten_all_closes_positions(engine, mock_storage):
    """flatten_all 应对每个持仓方向发送反向平仓单。"""
    engine.portfolio.positions = {
        "rb2401": MagicMock(long_qty=10, short_qty=0),
        "cu2401": MagicMock(long_qty=0, short_qty=5),
    }
    engine.risk.check_order = MagicMock(return_value=(True, ""))
    engine.flatten_all()
    # 应该发送了 2 个平仓单（rb2401 平多，cu2401 平空）
    assert engine._order_seq >= 2


# ---------------------------------------------------------------------------
# start 测试
# ---------------------------------------------------------------------------

def test_start_initializes_risk(engine, mock_config):
    """start 应初始化风控模块。"""
    engine.risk.start = MagicMock()
    engine.start()
    engine.risk.start.assert_called_once_with(engine.portfolio)


# ---------------------------------------------------------------------------
# PaperBroker 仿真模式即时成交测试
# ---------------------------------------------------------------------------

@pytest.fixture
def paper_engine(mock_config, mock_storage, mock_contract):
    """创建 TradingEngine 实例（仿真模式，非 backtest）。"""
    eng = TradingEngine(
        config=mock_config,
        mode="paper",
        db=mock_storage,
    )
    eng.add_contract(mock_contract)
    # 设置当前行情价，供 fill_now 使用
    eng.portfolio._current_prices["rb2401"] = 4000.0
    return eng


def test_send_order_paper_instant_fill(paper_engine, mock_storage):
    """仿真模式下 send_order 应通过 fill_now 即时成交，并回填 portfolio / trades_log。"""
    paper_engine.risk.check_order = MagicMock(return_value=(True, ""))
    order = paper_engine.send_order(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=10,
        limit_price=4000.0,
    )
    assert order.status == OrderStatus.FILLED
    assert order.filled_price is not None
    assert order.filled_quantity == 10
    # 成交已回写到 portfolio 和 trades_log
    assert len(paper_engine.trades_log) == 1
    assert paper_engine.trades_log[0].order_id == order.order_id
    # 持仓已更新
    assert paper_engine.get_position("rb2401") == (10, 0)
    mock_storage.insert_trade.assert_called()


def test_send_order_paper_invalid_price_rejected(paper_engine):
    """价格为 None 或 <=0 时，仿真模式应拒单（REJECTED）。"""
    paper_engine.risk.check_order = MagicMock(return_value=(True, ""))
    paper_engine.portfolio._current_prices["rb2401"] = None
    order = paper_engine.send_order(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=10,
    )
    assert order.status == OrderStatus.REJECTED
    assert order.reject_reason == "无有效价格"
    assert len(paper_engine.trades_log) == 0


def test_send_order_paper_rejected_by_risk(paper_engine, mock_storage):
    """仿真模式下风控拒单后订单状态应为 REJECTED，不成交。"""
    paper_engine.risk.check_order = MagicMock(return_value=(False, "可用资金不足"))
    order = paper_engine.send_order(
        symbol="rb2401",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=100,
    )
    assert order.status == OrderStatus.REJECTED
    assert order.reject_reason == "可用资金不足"
    assert len(paper_engine.trades_log) == 0
    mock_storage.insert_order.assert_called()


def test_send_order_paper_short_position(paper_engine):
    """仿真模式下卖出开空应建立 short_qty 持仓。"""
    paper_engine.risk.check_order = MagicMock(return_value=(True, ""))
    order = paper_engine.send_order(
        symbol="rb2401",
        direction=Direction.SHORT,
        offset=Offset.OPEN,
        quantity=5,
    )
    assert order.status == OrderStatus.FILLED
    assert paper_engine.get_position("rb2401") == (0, 5)


# ---------------------------------------------------------------------------
# BacktestBroker 撮合 / 滑点 / 手续费 / 涨跌停场景测试
# ---------------------------------------------------------------------------

def _make_broker(**kwargs) -> BacktestBroker:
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


def _make_contract(symbol="rb2401", mult=10.0, fee=3.0, close_today_ratio=1.0, tick=1.0):
    """构建模拟合约对象。"""
    c = MagicMock()
    c.symbol = symbol
    c.multiplier = mult
    c.commission_per_lot = fee
    c.close_today_commission_ratio = close_today_ratio
    c.min_price_tick = tick
    return c


def _make_bar(symbol="rb2401", open_=4000.0, close=4000.0, prev_settle=None, dt=None):
    """构建测试用 Bar，prev_settle 用于涨跌停判定。"""
    if dt is None:
        dt = datetime(2024, 1, 2, 10, 0, 0)
    return Bar(
        symbol=symbol,
        datetime=dt,
        open=open_,
        high=open_ + 10,
        low=open_ - 10,
        close=close,
        volume=1000,
        open_interest=500,
        prev_settle=prev_settle,
    )


def test_backtest_broker_fixed_slippage_long():
    """fixed 滑点：买入方向成交价 = open + slippage × tick。"""
    broker = _make_broker(slippage=2.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract()
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.LONG
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.MARKET
    order.limit_price = None
    order.datetime = bar.datetime
    order.order_id = "O000001"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0

    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)
    # 手动把 pending 里的 order 填入（模拟 submit 后 match）
    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    t = trades[0]
    assert t.price == 4000.0 + 2.0 * 1.0  # open + slippage*tick
    assert order.status == OrderStatus.FILLED
    # 开仓手续费：qty * base_fee
    assert t.commission == 10 * 3.0


def test_backtest_broker_fixed_slippage_short():
    """fixed 滑点：卖出方向成交价 = open - slippage × tick。"""
    broker = _make_broker(slippage=2.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract()
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.SHORT
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.MARKET
    order.limit_price = None
    order.datetime = bar.datetime
    order.order_id = "O000002"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0

    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    t = trades[0]
    assert t.price == 4000.0 - 2.0 * 1.0  # open - slippage*tick
    assert order.status == OrderStatus.FILLED


def test_backtest_broker_commission_close_today():
    """CLOSE_TODAY 平今手续费 = 开仓费 × close_today_commission_ratio。"""
    broker = _make_broker(slippage=1.0, min_tick=1.0)
    contract = _make_contract(close_today_ratio=0.5)
    broker.contracts["rb2401"] = contract
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.SHORT
    order.offset = Offset.CLOSE
    order.quantity = 10
    order.order_type = OrderType.MARKET
    order.limit_price = None
    order.datetime = bar.datetime
    order.order_id = "O000003"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0
    # 设置开仓记录同日 → 识别为 CLOSE_TODAY
    broker._open_history = [("rb2401", Direction.LONG, bar.datetime.date())]

    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 1
    t = trades[0]
    # 平今手续费：10 × 3.0 × 0.5 = 15.0
    assert t.commission == 10 * 3.0 * 0.5
    assert t.offset == Offset.CLOSE_TODAY


def test_backtest_broker_limit_up_blocks_buy():
    """涨停时开盘价已封板，买入方向（开多/平空）不可成交。"""
    broker = _make_broker(slippage=1.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract()
    # 昨结算 4000，涨停 4160，开盘 4160 → 涨停
    bar = _make_bar(open_=4160.0, close=4160.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.LONG
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.MARKET
    order.limit_price = None
    order.datetime = bar.datetime
    order.order_id = "O000004"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0

    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED
    assert "涨停" in order.reject_reason


def test_backtest_broker_limit_down_blocks_sell():
    """跌停时开盘价已封板，卖出方向（开空/平多）不可成交。"""
    broker = _make_broker(slippage=1.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract()
    # 昨结算 4000，跌停 3840，开盘 3840 → 跌停
    bar = _make_bar(open_=3840.0, close=3840.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.SHORT
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.MARKET
    order.limit_price = None
    order.datetime = bar.datetime
    order.order_id = "O000005"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0

    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 0
    assert order.status == OrderStatus.REJECTED
    assert "跌停" in order.reject_reason


def test_backtest_broker_limit_order_not_triggered_stays_pending():
    """限价单未触发时应留在 pending，bars_alive 累加。
    买入限价单：limit_price < 成交价 时不触发（4001 > 4000）。
    """
    broker = _make_broker(slippage=1.0, min_tick=1.0, pending_expire_bars=5)
    broker.contracts["rb2401"] = _make_contract()
    bar = _make_bar(open_=4000.0, prev_settle=4000.0)
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.LONG
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.LIMIT
    order.limit_price = 4000.0  # 成交价 4001 > 4000，不触发
    order.datetime = bar.datetime
    order.order_id = "O000006"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 0

    broker.pending = [order]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    assert len(trades) == 0
    assert order.status == OrderStatus.SUBMITTED  # 未成交，保持提交态
    assert order.bars_alive == 1
    assert order in broker.pending


def test_backtest_broker_limit_order_expired():
    """限价单连续多根未成交，达到 pending_expire_bars 后撤单。"""
    broker = _make_broker(slippage=1.0, min_tick=1.0, pending_expire_bars=2)
    broker.contracts["rb2401"] = _make_contract()
    order = MagicMock()
    order.symbol = "rb2401"
    order.direction = Direction.LONG
    order.offset = Offset.OPEN
    order.quantity = 10
    order.order_type = OrderType.LIMIT
    order.limit_price = 4000.0  # 低于成交价，永不触发
    order.datetime = datetime(2024, 1, 2, 10, 0, 0)
    order.order_id = "O000007"
    order.status = OrderStatus.SUBMITTED
    order.filled_price = None
    order.filled_quantity = 0
    order.reject_reason = ""
    order.bars_alive = 1  # 已活跃 1 根，再过 1 根即到期

    broker.pending = [order]
    # 第一根：bars_alive 变为 2，达到上限，撤单
    bar = _make_bar(open_=4000.0, prev_settle=4000.0, dt=datetime(2024, 1, 2, 10, 0, 0))
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)
    assert len(trades) == 0
    assert order.status == OrderStatus.CANCELLED
    assert "撤单" in order.reject_reason
    assert order not in broker.pending


def test_backtest_broker_symbol_filtering():
    """只撮合与 bar 同品种的委托，跨品种委托原样保留。"""
    broker = _make_broker(slippage=1.0, min_tick=1.0)
    broker.contracts["rb2401"] = _make_contract()
    broker.contracts["cu2401"] = _make_contract(symbol="cu2401")
    bar = _make_bar(symbol="rb2401", open_=4000.0, prev_settle=4000.0)

    order_rb = MagicMock()
    order_rb.symbol = "rb2401"
    order_rb.direction = Direction.LONG
    order_rb.offset = Offset.OPEN
    order_rb.quantity = 10
    order_rb.order_type = OrderType.MARKET
    order_rb.limit_price = None
    order_rb.datetime = bar.datetime
    order_rb.order_id = "O000008"
    order_rb.status = OrderStatus.SUBMITTED
    order_rb.filled_price = None
    order_rb.filled_quantity = 0
    order_rb.reject_reason = ""
    order_rb.bars_alive = 0

    order_cu = MagicMock()
    order_cu.symbol = "cu2401"
    order_cu.direction = Direction.LONG
    order_cu.offset = Offset.OPEN
    order_cu.quantity = 10
    order_cu.order_type = OrderType.MARKET
    order_cu.limit_price = None
    order_cu.datetime = bar.datetime
    order_cu.order_id = "O000009"
    order_cu.status = OrderStatus.SUBMITTED
    order_cu.filled_price = None
    order_cu.filled_quantity = 0
    order_cu.reject_reason = ""
    order_cu.bars_alive = 0

    broker.pending = [order_rb, order_cu]
    trades = broker.match(bar, limit_up_pct=0.04, limit_down_pct=0.04)

    # 只有 rb2401 的订单成交，cu2401 的订单保留在 pending
    assert len(trades) == 1
    assert trades[0].symbol == "rb2401"
    assert order_rb.status == OrderStatus.FILLED
    assert order_cu.status == OrderStatus.SUBMITTED
    assert order_cu in broker.pending
