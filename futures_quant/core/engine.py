"""交易引擎（回测 / 仿真 / 实盘共用核心）。

职责：
    1) 接收策略信号 -> 风控校验 -> 经纪商撮合 -> 组合记账；
    2) 每根 bar 更新权益、执行风控后检、记录资金曲线；
    3) 风控触发时平仓锁仓。
回测与仿真的差异仅在撮合时机（next_open vs 即时），由 broker 决定。
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from ..broker.backtest_broker import BacktestBroker
from ..broker.paper import PaperBroker
from ..config.settings import Config
from ..core.portfolio import Portfolio
from ..core.types import Bar, Direction, Offset, Order, OrderStatus, Trade
from ..data.price_limit import PriceLimitManager
from ..risk.risk_manager import RiskManager
from ..storage import StorageBackend


def _parse_delivery(value) -> Optional[object]:
    """将交割日字符串解析为 date 对象；支持 'YYYY-MM-DD' / 'YYYYMMDD'；非法返回 None。"""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:  # noqa: BLE001
            continue
    return None


class TradingEngine:
    """交易引擎：逐根 K 线驱动策略信号、撮合委托、维护账户与成交日志，并保证无未来函数。

    职责：
        1) 接收策略信号 -> 风控校验 -> 经纪商撮合 -> 组合记账；
        2) 每根 bar 更新权益、执行风控后检、记录资金曲线；
        3) 风控触发时平仓锁仓。

    回测与仿真的差异仅在撮合时机（next_open vs 即时），由 broker 决定。

    线程安全：本类非线程安全，应在单线程事件驱动循环中使用。
    """

    def __init__(
        self,
        config: Config,
        logger=None,
        mode: str = "backtest",
        db: Optional[StorageBackend] = None,
        multiplier: Optional[float] = None,
    ) -> None:
        """初始化交易引擎实例。

        参数:
            config: Config —— 回测/仿真配置对象，包含账户、回测、风控等子配置。
            logger: 可选日志记录器，用于输出拒单、交割、策略异常等信息。
            mode: str —— 驱动模式，"backtest" 使用 BacktestBroker（撮合延迟一根 bar），
                其他值使用 PaperBroker（即时撮合）。
            db: Optional[StorageBackend] —— 可选存储后端，用于持久化订单、成交、权益点。
            multiplier: Optional[float] —— 合约乘数覆盖值，优先于 config.account.multiplier。

        返回:
            无。
        """
        self.config = config
        self.mode = mode
        self.logger = logger
        self.db = db

        acc = config.account
        # M2.4：先创建 contracts dict，共享给 portfolio（合约级保证金率/手续费/乘数覆盖）
        self.contracts: dict = {}
        self.portfolio = Portfolio(
            initial_capital=acc.initial_capital,
            margin_rate=acc.margin_rate,
            commission_per_lot=acc.commission_per_lot,
            logger=logger,
            multiplier=multiplier if multiplier else acc.multiplier,
            close_today_ratio=acc.close_today_ratio,
            contracts=self.contracts,
        )
        self.risk = RiskManager(config.risk, logger)

        self.strategies: list = []
        self.equity_curve: List[tuple] = []  # (datetime, equity, available)
        self.trades_log: List[Trade] = []
        self._order_seq = 0
        self._current_dt = None
        self._equity_peak = 0.0  # 增量维护资金峰值，避免每根 bar 全量扫描 O(n^2)

        bt = config.backtest
        # 扩板状态机「未启用」：无法用可核对的交易所规则验证，先保留对象以兼容
        # 外部引用，但 process_bar 不再调用 update()，撮合只用基准涨跌停幅度。
        self.price_limit_mgr = PriceLimitManager(
            default_limit=bt.limit_up_pct,
            default_step=bt.limit_expand_step,
            default_max_level=bt.limit_max_level,
        )
        if mode == "backtest":
            self.broker = BacktestBroker(
                slippage=bt.slippage,
                contracts=self.contracts,
                slip_mode=bt.slip_mode,
                slip_ratio=bt.slip_ratio,
                slip_atr_k=bt.slip_atr_k,
                atr_window=bt.atr_window,
                limit_up_pct=bt.limit_up_pct,
                limit_down_pct=bt.limit_down_pct,
                pending_expire_bars=getattr(bt, "pending_expire_bars", 5),
            )
        else:
            self.broker = PaperBroker(slippage=bt.slippage, contracts=self.contracts)

    # ---------- 注册 ----------
    def add_contract(self, contract) -> None:
        """注册合约参数到引擎，供保证金/手续费/乘数计算使用。

        参数:
            contract: 合约对象，需包含 symbol、multiplier、margin_rate 等字段。

        返回:
            无。
        """
        self.contracts[contract.symbol] = contract

    def register_strategy(self, strategy) -> None:
        """将策略实例注册到引擎，建立策略与引擎的双向引用。

        参数:
            strategy: 策略对象，需实现 on_bar(bar) 接口，并包含 symbol、name 属性。

        返回:
            无。
        """
        strategy.engine = self
        self.strategies.append(strategy)

    def get_position(self, symbol: str) -> tuple:
        """查询指定合约的多空持仓数量。

        参数:
            symbol: str —— 合约代码，如 "RB2601.SHFE"。

        返回:
            tuple —— (long_qty, short_qty)，持仓为空时返回 (0, 0)。
        """
        pos = self.portfolio.positions.get(symbol)
        return (pos.long_qty, pos.short_qty) if pos else (0, 0)

    # ---------- 下单 ----------
    def send_order(
        self,
        symbol,
        direction: Direction,
        offset: Offset,
        quantity: int,
        order_type=None,
        limit_price=None,
    ) -> Optional[Order]:
        """发送交易订单，经过风控校验后提交给经纪商撮合。

        下单流程：
            1) 构造 Order 对象，记录当前时间戳与订单序号；
            2) 调用 RiskManager.check_order 进行风控校验（保证金、仓位上限等）；
            3) 若被拒单，标记 OrderStatus.REJECTED 并记录日志；
            4) 回测模式下提交给 BacktestBroker（次根 bar 开盘撮合）；
            5) 仿真/实盘模式下按当前价格立即撮合成交。

        参数:
            symbol: str —— 合约代码。
            direction: Direction —— 交易方向（LONG / SHORT）。
            offset: Offset —— 开平标志（OPEN / CLOSE / CLOSE_TODAY / CLOSE_YESTERDAY）。
            quantity: int —— 下单手数。
            order_type: 可选，订单类型，默认 OrderType.MARKET。
            limit_price: 可选，限价单价格。

        返回:
            Optional[Order] —— 委托订单对象，即使被拒单也会返回（状态为 REJECTED）。
        """
        from ..core.types import OrderType

        order_type = order_type or OrderType.MARKET
        self._order_seq += 1
        order = Order(
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            datetime=self._current_dt,
            order_id=f"O{self._order_seq:06d}",
        )
        contract = self.contracts.get(symbol)
        ok, reason = self.risk.check_order(order, self.portfolio, contract, self._current_dt)
        if not ok:
            order.status = OrderStatus.REJECTED
            order.reject_reason = reason
            if self.logger:
                self.logger.warning(
                    f"[拒单] {symbol} {direction.value} {offset.value} " f"{quantity} -> {reason}"
                )
            if self.db:
                self.db.insert_order(order)
            return order

        if self.db:
            self.db.insert_order(order)

        if self.mode == "backtest":
            self.broker.submit(order)
        else:
            price = self.portfolio._current_prices.get(symbol)
            for t in self.broker.fill_now(order, price):
                self._accept_trade(t)
        return order

    def _accept_trade(self, trade: Trade) -> None:
        """处理成交回报：组合记账、成交日志、持久化。

        参数:
            trade: Trade —— 已撮合的成交记录。

        返回:
            无。
        """
        self.portfolio.process_trade(trade)
        self.trades_log.append(trade)
        if self.db:
            self.db.insert_trade(trade)

    # ---------- 主循环（按 bar 驱动） ----------
    def process_bar(self, bar: Bar) -> None:
        """处理单根 K 线，是回测引擎的核心事件驱动入口。

        执行顺序：
            1) 更新当前时间与品种最新价；
            2) 交割日临近强制平仓（期货不可持仓进入交割月）；
            3) 回测模式下经纪商撮合（当根 bar 的 open / next_open）；
            4) 策略 on_bar 产生信号（信号基于当前 bar 收盘，下一根撮合，无未来函数）；
            5) 风控 on_new_bar 检查（回撤、日亏损等触发则全平）；
            6) 记录权益曲线点与资金曲线落地。

        参数:
            bar: Bar —— 单根 K 线数据，含 open/high/low/close/volume/settle/prev_settle。

        返回:
            无。
        """
        self._current_dt = bar.datetime
        self.portfolio.update_price(bar.symbol, bar.close)

        # 交割日临近强制平仓（期货不能持有进入交割月/交割日之后）
        contract = self.contracts.get(bar.symbol)
        ddate = _parse_delivery(contract.delivery_date) if contract else None
        if ddate is not None:
            try:
                bdate = bar.datetime.date() if hasattr(bar.datetime, "date") else None
            except Exception:  # noqa: BLE001
                bdate = None
            if bdate is not None and bdate >= ddate:
                pos = self.portfolio.positions.get(bar.symbol)
                if pos and (pos.long_qty or pos.short_qty):
                    if self.logger:
                        self.logger.warning(
                            f"[交割] {bar.symbol} 临近交割日 {contract.delivery_date}，"
                            f"强制平掉全部持仓"
                        )
                    self.flatten_all()

        if self.mode == "backtest":
            # 第二轮 P0-7：扩板状态机停用（无法核对交易所规则），不再用当根
            # close 计算 level 并影响当根开盘撮合。涨跌停限价带由 broker 按
            # 「上一交易日结算价 × 基准幅度」独立判定（见 bar.prev_settle）。
            for t in self.broker.match(bar):
                self._accept_trade(t)

        for strat in self.strategies:
            if strat.symbol == bar.symbol:
                try:
                    strat.on_bar(bar)
                except Exception as exc:
                    if self.logger:
                        self.logger.error(f"[策略异常] {strat.name}: {exc}")

        triggered = self.risk.on_new_bar(self.portfolio, bar.datetime)
        if triggered:
            self.flatten_all()

        eq = self.portfolio.equity()
        # 第二轮 P0：可用资金由同一份权益推导，避免 available() 内部重复算浮动盈亏
        avail = eq - self.portfolio.used_margin()
        if eq > self._equity_peak:
            self._equity_peak = eq
        peak = self._equity_peak
        dd = (peak - eq) / peak if peak > 0 else 0.0
        self.equity_curve.append((bar.datetime, eq, avail))

        # 行情 / 资金曲线落地（仅 live / 仿真模式逐笔写入；回测量大且已有文件导出，跳过以保性能）
        if self.db and self.mode != "backtest":
            self.db.insert_bars([bar])
            self.db.save_equity_point(bar.datetime, eq, avail, dd)

    def flatten_all(self) -> None:
        """风控触发时平掉所有持仓（锁仓），对每个持仓方向发出反向平仓单。

        返回:
            无。
        """
        for sym, pos in list(self.portfolio.positions.items()):
            if pos.long_qty > 0:
                self.send_order(sym, Direction.SHORT, Offset.CLOSE, pos.long_qty)
            if pos.short_qty > 0:
                self.send_order(sym, Direction.LONG, Offset.CLOSE, pos.short_qty)

    def start(self) -> None:
        """启动引擎风控模块，在回测开始前调用。

        返回:
            无。
        """
        self.risk.start(self.portfolio)
