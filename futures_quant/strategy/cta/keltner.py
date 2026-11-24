"""Keltner Channel CTA 策略。

基于凯尔特纳通道的突破策略。
"""

from __future__ import annotations
from futures_quant.strategy.base import StrategyBase
from futures_quant.core.indicators import donchian_last


class Keltner(StrategyBase):
    """凯尔特纳通道突破策略。

    价格突破通道上/下沿时触发开仓，通道内波动时的跟踪止损。
    """

    name = "凯尔特纳"
    default_params = {
        "n": 20,
        "k": 1.5,
        "lots": 1,
    }

    def _window_size(self) -> int:
        """指标所需历史根数。

        返回:
            int"""
        return int(self.params["n"] + 5)

    def on_bar(self, bar: object) -> None:
        """处理单根K线，根据 Keltner 通道逻辑产生信号。

        参数:
            bar: Bar - 当前K线数据。
        """
        from futures_quant.core.types import Direction, Offset

        self._push(bar)
        p = self.params
        if len(self._closes) < p["n"] + 1:
            return

        # 内核契约：sma_last / atr_last 均返回标量 float
        # Keltner 通道：中轨 = SMA，上下轨 = 中轨 ± k * ATR
        from futures_quant.core.indicators import atr_last, sma_last

        mid_val = float(sma_last(self._closes, p["n"]))
        atr_val_float = float(atr_last(self._highs, self._lows, self._closes, p["n"]))

        close = float(self._closes[-1])
        # nan 守卫：数据不足时指标返回 nan，跳过本根（不产生信号）
        if mid_val != mid_val or atr_val_float != atr_val_float:
            return

        upper = mid_val + p["k"] * atr_val_float
        lower = mid_val - p["k"] * atr_val_float

        long_qty, short_qty = self.position()

        if long_qty > 0:
            # 已多头，若价格跌破下轨则平仓
            if close < lower:
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
            return

        if short_qty > 0:
            # 已空头，若价格突破上轨则平仓
            if close > upper:
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
            return

        # 开仓信号：价格突破上沿开多，跌破下沿开空
        if close > upper:
            self.send_order(Direction.LONG, Offset.OPEN, p["lots"])
        elif close < lower:
            self.send_order(Direction.SHORT, Offset.OPEN, p["lots"])

    def reset(self) -> None:
        """重置策略状态。"""
        super().reset()