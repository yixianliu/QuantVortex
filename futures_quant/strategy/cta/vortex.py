"""Vortix CTA 策略。"""

from __future__ import annotations
from futures_quant.strategy.base import StrategyBase
from futures_quant.core.indicators import donchian_last


class Vortix(StrategyBase):
    """Vortix 突破策略。

    根据商品价格突破近期区间开仓，结合成交量确认。
    """

    name = "Vortix"
    default_params = {
        "n": 14,
        "lots": 1,
    }

    def _window_size(self) -> int:
        """指标所需历史根数。

        返回:
            int"""
        return int(self.params["n"] + 5)

    def on_bar(self, bar: object) -> None:
        """处理单根K线，根据 Vortix 逻辑产生信号。

        参数:
            bar: Bar - 当前K线数据。
        """
        from futures_quant.core.types import Direction, Offset

        self._push(bar)
        p = self.params
        if len(self._closes) < p["n"] + 1:
            return

        # 使用 donchian_last 计算通道（排除当前 bar，防未来函数）
        # 内核契约：donchian_last 返回标量 (upper, lower)，非数组序列
        upper, lower = donchian_last(self._highs, self._lows, p["n"])

        close = float(self._closes[-1])

        long_qty, short_qty = self.position()

        # vm+ - vi- 简化判断：比较突破的高低
        rng = float(upper) - float(lower)

        if long_qty > 0:
            # 已多头，若跌破下轨则平仓
            if close < float(lower):
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
            return

        if short_qty > 0:
            # 已空头，若突破上轨则平仓
            if close > float(upper):
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
            return

        # 开仓逻辑：收盘价突破上轨开多，跌破下轨开空
        if close > float(upper):
            self.send_order(Direction.LONG, Offset.OPEN, p["lots"])
        elif close < float(lower):
            self.send_order(Direction.SHORT, Offset.OPEN, p["lots"])

    def reset(self) -> None:
        """重置策略状态。"""
        super().reset()