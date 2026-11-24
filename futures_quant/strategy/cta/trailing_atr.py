"""Trailing ATR CTA 策略。

使用 ATR 进行 trailing stop 的跟踪止损策略。
"""

from __future__ import annotations
from futures_quant.strategy.base import StrategyBase
from futures_quant.core.indicators import atr_last


class TrailingATR(StrategyBase):
    """ATR trailing stop 策略。

    价格突破阈值开仓，使用 ATR 进行动态止损跟踪。
    """

    name = "ATR trailing"
    default_params = {
        "n": 14,
        "k": 3.0,
        "lots": 1,
    }
    # 跟踪止损价：on_bar 在持仓分支引用 self._stop，必须给出初始值，
    # 否则平仓后首根持仓 bar 直接 AttributeError（历史缺陷修复）。
    _stop: "float | None" = None

    def reset(self) -> None:
        """重置策略状态（清除跟踪止损价，避免跨回测泄漏）。"""
        super().reset()
        self._stop = None

    def _window_size(self) -> int:
        """指标所需历史根数。

        返回:
            int"""
        return int(self.params["n"] + 5)

    def on_bar(self, bar: object) -> None:
        """处理单根K线，根据 ATR trailing 逻辑产生信号。

        参数:
            bar: Bar - 当前K线数据。
        """
        from futures_quant.core.types import Direction, Offset

        self._push(bar)
        p = self.params
        if len(self._closes) < p["n"] + 1:
            return

        # 计算 ATR（内核契约：atr_last 返回标量 float）
        a = atr_last(self._highs, self._lows, self._closes, p["n"])

        close = float(self._closes[-1])
        long_qty, short_qty = self.position()

        if long_qty > 0:
            # 已多头，更新 trailing stop
            # 止损价：当前 close - k * ATR
            stop_price = close - p["k"] * float(a)
            # 如果止损价高于上一停损价，则更新（锁定利润）
            if self._stop is None or stop_price > self._stop:
                self._stop = stop_price
            # 如果价格跌破止损，则平仓
            if close < self._stop:
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
            return

        if short_qty > 0:
            # 已空头，更新 trailing stop
            # 止损价：当前 close + k * ATR
            stop_price = close + p["k"] * float(a)
            # 如果止损价低于上一停损价，则更新（锁定利润）
            if self._stop is None or stop_price < self._stop:
                self._stop = stop_price
            # 如果价格突破止损，则平仓
            if close > self._stop:
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
            return

        # 开仓逻辑：收盘价突破「前收 + k*ATR」开多，跌破「前收 - k*ATR」开空
        # 阈值基准取前一根收盘价（与旧向量化版 generate_signals 语义一致）；
        # 若以当前 close 为基准则 close > close + k*ATR 恒假，永远无法开仓。
        close_prev = float(self._closes[-2]) if len(self._closes) >= 2 else close
        up = close_prev + p["k"] * float(a)
        dn = close_prev - p["k"] * float(a)

        if close > up:
            self.send_order(Direction.LONG, Offset.OPEN, p["lots"])
        elif close < dn:
            self.send_order(Direction.SHORT, Offset.OPEN, p["lots"])

    def reset(self) -> None:
        """重置策略状态。"""
        super().reset()
        self._stop = None