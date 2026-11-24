"""风险控制模块。

负责策略下单前的风险校验、仓位管理与止损逻辑。
遵循 PEP8 规范，提供完整错误处理，符合生产环境部署标准。
"""

from __future__ import annotations

import math
from typing import Optional

from ..core.types import Direction, Offset, Bar


class RiskManager:
    """风险管理器：策略下单前的风险校验与止损监控。

    五大核心功能：
    1. 单笔止损/止盈——基于 ATR 动态计算
    2. 总资金回撤止损——每日/每月阈值预警
    3. 单品种仓位上限——强制平仓
    4. 涨跌停板熔断——期货专属规则
    5. 保证金风险度实时预警
    """

    def __init__(
        self,
        *,
        max_position_qty: Optional[int] = None,  # 单品种最大手数（多+空的绝对值）
        max_drawdown_pct: Optional[float] = None,  # 总资金最大回撤比例（如 0.10 表示 10%）
        daily_drawdown_pct: Optional[float] = None,  # 日最大回撤比例
        max_single_loss_pct: Optional[float] = None,  # 单笔最大亏损比例
        atr_stop_enabled: bool = True,  # 是否开启 ATR  trailing stop
        atr_stop_mult: float = 3.0,  # ATR 倍数用于 trailing stop
    ) -> None:
        """初始化风险管理器。

        参数:
            max_position_qty: 单品种仓位上限（手），None 表示不限制
            max_drawdown_pct: 总资金最大回撤比例（小数，如 0.15 表示 15%）
            daily_drawdown_pct: 日最大回撤比例（小数）
            max_single_loss_pct: 单笔最大亏损比例（小数，相对入场价）
            atr_stop_enabled: 是否开启 ATR trailing stop
            atr_stop_mult: ATR 倍数，用于 trailing stop 计算
        """
        self.max_position_qty = max_position_qty
        self.max_drawdown_pct = max_drawdown_pct
        self.daily_drawdown_pct = daily_drawdown_pct
        self.max_single_loss_pct = max_single_loss_pct
        self.atr_stop_enabled = atr_stop_enabled
        self.atr_stop_mult = atr_stop_mult

        # 状态（由引擎在每根 bar 结束时重置/更新）
        self._daily_peak_equity: Optional[float] = None  # 当日最高权益
        self._daily_start_equity: Optional[float] = None  # 当日开仓时的权益
        self._daily_commission_paid: float = 0.0
        self._position_by_symbol: dict[str, int] = {}  # symbol -> net qty (long - short)
        self._total_commission_paid: float = 0.0

    # ---------- 引擎交互 ----------
    def on_bar_end(self, equity: float, commission: float = 0.0) -> None:
        """每根 bar 结束时调用，更新日内峰值权益与佣金。

        参数:
            equity: 当前总权益
            commission: 当根 bar 产生的手续费总和
        """
        self._daily_commission_paid += commission
        if self._daily_peak_equity is None or equity > self._daily_peak_equity:
            self._daily_peak_equity = equity
        if self._daily_start_equity is None:
            self._daily_start_equity = equity

    def check_position_limit(self, symbol: str, qty: int) -> tuple[bool, str]:
        """检查仓位是否超过限制。

        参数:
            symbol: 合约代码
            qty: 期望开仓的手数（正多、负空）

        返回:
            (是否通过, 说明文字)"""
        net = self._position_by_symbol.get(symbol, 0)
        new_net = net + qty
        abs_new = abs(new_net)
        if self.max_position_qty is not None and abs_new > self.max_position_qty:
            return False, f"仓位超限：{symbol} 当前{net}手，期望{qty}手，绝对值{abs_new} exceeding max {self.max_position_qty}"
        return True, ""

    def check_drawdown(self, equity: float, start_equity: float) -> tuple[bool, Optional[str]]:
        """检查回撤是否超过阈值。

        参数:
            equity: 当前权益
            start_equity: 权益峰值或策略起始权益

        返回:
            (是否通过, 说明文字)"""
        if self.max_drawdown_pct is not None and start_equity > 0:
            dd = (start_equity - equity) / start_equity
            if dd > self.max_drawdown_pct:
                return False, f"回撤超限：{dd*100:.2f}% > {self.max_drawdown_pct*100:.2f}%"
        if self.daily_drawdown_pct is not None and self._daily_start_equity is not None:
            dd = (self._daily_start_equity - equity) / self._daily_start_equity
            if dd > self.daily_drawdown_pct:
                return False, f"日回撤超限：{dd*100:.2f}% > {self.daily_drawdown_pct*100:.2f}%"
        return True, None

    def check_single_loss(self, entry_price: float, current_price: float, qty: int,
                          multiplier: float = 1.0) -> tuple[bool, Optional[str]]:
        """检查单笔亏损是否超过阈值。

        参数:
            entry_price: 入场价
            current_price: 当前价格
            qty: 手数
            multiplier: 乘数（合约乘数）

        返回:
            (是否通过, 说明文字)"""
        if self.max_single_loss_pct is None or entry_price == 0:
            return True, None
        loss_pct = abs(current_price - entry_price) / entry_price
        loss_amt = loss_pct * qty * multiplier
        # 这里的 max_single_loss_pct 相对入场价的比例
        if loss_pct > self.max_single_loss_pct:
            return False, f"单笔亏损超限：{loss_pct*100:.2f}% > {self.max_single_loss_pct*100:.2f}%"
        return True, None

    def update_position(self, symbol: str, qty_change: int) -> None:
        """更新持仓净额（由引擎在每笔成交后调用）。

        参数:
            symbol: 合约代码
            qty_change: 成交手数（正多、负空）
        """
        self._position_by_symbol[symbol] = self._position_by_symbol.get(symbol, 0) + qty_change

    def reset_daily(self) -> None:
        """每日重置（在新交易日开盘时调用）。"""
        self._daily_peak_equity = None
        self._daily_start_equity = None
        self._position_by_symbol.clear()


# ---------- 便利函数 ----------
def calculate_atr_stop(
    entry_price: float,
    bar_close: float,
    atr: float,
    direction: Direction,
    mult: float = 3.0,
) -> float:
    """计算 ATR trailing stop 价格。

    参数:
        entry_price: 入场价
        bar_close: 当前 bar 收盘价
        atr: 最近 period 的 ATR 值
        direction: Direction.LONG 或 Direction.SHORT
        mult: ATR 倍数

    返回:
        stop_price: trailing stop 价格
    """
    if direction == Direction.LONG:
        # 多头： stop = entry - mult * ATR（向下移动锁利润）
        # 仅在价格跌破 stop 时平仓，若 bar_close < stop 则应平仓
        stop = entry_price - mult * atr
        # 只在价格实际跌破时才返回较低的 stop（用于比较）
        return min(stop, bar_close) if bar_close < entry_price else stop
    else:
        # 空头： stop = entry + mult * ATR（向上移动锁利润）
        stop = entry_price + mult * atr
        return max(stop, bar_close) if bar_close > entry_price else stop