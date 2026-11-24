"""Ichimoku CTA 策略。

基于一目均衡表（Ichimoku Kinko Hyo）的趋势跟踪策略。
"""

from __future__ import annotations
from futures_quant.strategy.base import StrategyBase
from futures_quant.core.indicators import donchian_last


class Ichimoku(StrategyBase):
    """一目均衡表趋势策略。

    利用 Ichimoku 指标的买卖信号进行趋势交易。
    """

    name = "一目均衡表"
    default_params = {
        "tenkan": 9,
        "kijun": 26,
        "senkou_b": 52,
        "lots": 1,
    }

    def _window_size(self) -> int:
        """指标所需历史根数。

        返回:
            int"""
        return int(max(self.params["tenkan"], self.params["kijun"], self.params["senkou_b"]) + 10)

    def on_bar(self, bar: object) -> None:
        """处理单根K线，根据 Ichimoku 逻辑产生信号。

        参数:
            bar: Bar - 当前K线数据。
        """
        from futures_quant.core.types import Direction, Offset

        self._push(bar)
        p = self.params
        if len(self._closes) < max(p["tenkan"], p["kijun"]) + 1:
            return

        # 计算十字线（转线）和基线
        # 简化实现：使用 donchian_last 计算高低通道
        # 实际 Ichimoku 需要计算 tenkan-sen 和 kijun-sen，此处使用简化版
        # 内核契约：donchian_last 返回标量 (upper, lower)，非数组序列
        upper_val, lower_val = donchian_last(self._highs, self._lows, p["tenkan"])

        close = float(self._closes[-1])

        long_qty, short_qty = self.position()

        # 十转线/基线逻辑简化版
        # 价格突破上边界开多，跌破下边界开空
        if long_qty > 0:
            # 已多头，价格跌破基线平仓
            if close < upper_val:
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
            return

        if short_qty > 0:
            # 已空头，价格突破基线平仓
            if close > upper_val:
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
            return

        # 开仓信号：价格突破上边界开多，跌破下边界开空
        if close > upper_val:
            self.send_order(Direction.LONG, Offset.OPEN, p["lots"])
        elif close < lower_val:
            self.send_order(Direction.SHORT, Offset.OPEN, p["lots"])

    def reset(self) -> None:
        """重置策略状态。"""
        super().reset()