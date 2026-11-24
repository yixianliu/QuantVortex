"""CTA Dual Thrust 策略。

M4.1 扩展 CTA。
"""

from __future__ import annotations
from futures_quant.strategy.base import StrategyBase
from futures_quant.core.indicators import donchian_last


class DualThrust(StrategyBase):
    """双均线/唐奇安双 thrust 策略。

    基于当前K线的开盘价前一根K线的最高/最低价突破开仓。
    """

    name = "双线突破"
    default_params = {
        "n": 20,
        "k": 0.5,
        "lots": 1,
    }

    def _window_size(self) -> int:
        """指标所需历史根数。

        返回:
            int"""
        return int(self.params["n"] + 5)

    def on_bar(self, bar: object) -> None:
        """处理单根K线，根据双线突破逻辑产生信号。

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

        # 计算当前范围（前置 len 守卫已保证数据充足，不会取到 nan）
        rng = float(upper) - float(lower)

        # 使用前一根 close 进行阈值比较（与原生 generate_signals 保持一致）
        close_prev = float(self._closes[-2]) if len(self._closes) >= 2 else float(self._closes[-1])

        long_qty, short_qty = self.position()

        if long_qty > 0:
            # 已多头，若回落跌破下轨则平仓
            if float(self._closes[-1]) < float(lower):
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
            return

        if short_qty > 0:
            # 已空头，若反弹突破上轨则平仓
            if float(self._closes[-1]) > float(upper):
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
            return

        # 原生逻辑：close_shift(1) + k*range 作为买入阈值
        up = close_prev + p["k"] * rng
        dn = close_prev - p["k"] * rng

        if float(self._closes[-1]) > up:
            # 收盘价突破上阈值，开多
            self.send_order(Direction.LONG, Offset.OPEN, p["lots"])
        elif float(self._closes[-1]) < dn:
            # 收盘价跌破下阈值，开空
            self.send_order(Direction.SHORT, Offset.OPEN, p["lots"])

    def reset(self) -> None:
        """重置策略状态。"""
        super().reset()
        self._last_price = None