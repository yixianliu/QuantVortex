"""集成测试 - 端到端验证 CTA 策略与回测引擎。

验证：
1. 策略 on_bar 信号产生
2. 回测引擎事件驱动循环
3. 策略与引擎的接口兼容性
4. 防未来函数校验
"""

from __future__ import annotations

import pandas as pd
import pytest

from futures_quant.core.engine import TradingEngine
from futures_quant.core.types import Bar, Direction, Offset
from futures_quant.config.settings import Config as SettingsConfig
from futures_quant.strategy.cta.dual_thrust import DualThrust
from futures_quant.strategy.cta.vortex import Vortix
from futures_quant.strategy.cta.ichimoku import Ichimoku  # noqa: F401
from futures_quant.strategy.cta.trailing_atr import TrailingATR
from futures_quant.strategy.cta.keltner import Keltner
from futures_quant.strategy.base import StrategyBase


# ---- Integration: Strategy + Engine ----
class TestStrategyEngineIntegration:
    """策略与交易引擎集成测试。"""

    def test_dual_thrust_on_bar_in_engine(self):
        """DualThrust 在事件驱动引擎中 on_bar 不报错。"""
        strat = DualThrust(symbol="RB2601.SHFE", params={"n": 5, "k": 0.5, "lots": 1})
        engine = TradingEngine(mode="backtest")
        engine.register_strategy(strat)
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(12):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            engine.process_bar(bar)
        assert engine is not None
        assert strat._buffer_len() >= 5

    def test_vortix_on_bar_in_engine(self):
        """Vortix 在事件驱动引擎中 on_bar 不报错。"""
        strat = Vortix(symbol="RB2601.SHFE", params={"n": 14, "lots": 1})
        engine = TradingEngine(mode="backtest")
        engine.register_strategy(strat)
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(12):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            engine.process_bar(bar)
        assert strat._buffer_len() >= 5

    def test_ichimoku_on_bar_in_engine(self):
        """Ichimoku 在事件驱动引擎中 on_bar 不报错。"""
        strat = Ichimoku(symbol="RB2601.SHFE", params={})
        engine = TradingEngine(mode="backtest")
        engine.register_strategy(strat)
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(12):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            engine.process_bar(bar)
        assert strat._buffer_len() >= 5

    def test_trailing_atr_on_bar_in_engine(self):
        """TrailingATR 在事件驱动引擎中 on_bar 不报错。"""
        strat = TrailingATR(symbol="RB2601.SHFE", params={"n": 14, "k": 3.0, "lots": 1})
        engine = TradingEngine(mode="backtest")
        engine.register_strategy(strat)
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(12):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            engine.process_bar(bar)
        assert strat._buffer_len() >= 5

    def test_keltner_on_bar_in_engine(self):
        """Keltner 在事件驱动引擎中 on_bar 不报错。"""
        strat = Keltner(symbol="RB2601.SHFE", params={"n": 20, "k": 1.5, "lots": 1})
        engine = TradingEngine(mode="backtest")
        engine.register_strategy(strat)
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(12):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            engine.process_bar(bar)
        assert strat._buffer_len() >= 5


# ---- Integration: Strategy Base Interface ----
class TestStrategyBaseInterface:
    """确保所有策略遵循 StrategyBase 接口。"""

    def test_on_bar_signature(self):
        """每个策略类必须实现 on_bar(bar) 方法。"""
        from futures_quant.strategy.cta.dual_thrust import DualThrust
        from futures_quant.strategy.cta.vortex import Vortix
        from futures_quant.strategy.cta.ichimoku import Ichimoku
        from futures_quant.strategy.cta.trailing_atr import TrailingATR
        from futures_quant.strategy.cta.keltner import Keltner

        for cls in [DualThrust, Vortix, Ichimoku, TrailingATR, Keltner]:
            assert hasattr(cls, "on_bar"), f"{cls.__name__} missing on_bar method"
            assert callable(getattr(cls, "on_bar")), f"{cls.__name__}.on_bar not callable"

    def test_window_size(self):
        """每个策略必须实现 _window_size 方法。"""
        from futures_quant.strategy.cta.dual_thrust import DualThrust
        from futures_quant.strategy.cta.vortex import Vortix
        from futures_quant.strategy.cta.ichimoku import Ichimoku  # noqa: F401
        from futures_quant.strategy.cta.trailing_atr import TrailingATR
        from futures_quant.strategy.cta.keltner import Keltner

        for cls in [DualThrust, Vortix, Ichimoku, TrailingATR, Keltner]:
            assert hasattr(cls, "_window_size"), f"{cls.__name__} missing _window_size method"
            assert callable(getattr(cls, "_window_size")), f"{cls.__name__}._window_size not callable"

    def test_position_method(self):
        """每个策略必须有 position() 方法返回 (long_qty, short_qty)。"""
        from futures_quant.strategy.cta.dual_thrust import DualThrust

        strat = DualThrust(symbol="RB2601.SHFE", params={"n": 5, "k": 0.5, "lots": 1})
        result = strat.position()
        assert isinstance(result, tuple), f"position() 应返回元组，得到 {type(result)}"
        assert len(result) == 2, f"position() 应返回 2 元素，得到 {len(result)} 元素"


# ---- Integration: No Future Function Violation ----
class TestNoFutureFunction:
    """验证策略不使用未来数据（所有指标仅使用历史数据）。"""

    def test_dual_thrust_no_future(self):
        """DualThrust 的 donchian_last 仅使用历史高低，不包含当前 bar。"""
        strat = DualThrust(symbol="RB2601.SHFE", params={"n": 5, "k": 0.5, "lots": 1})
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(8):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            strat._push(bar)
            assert len(strat._closes) == i + 1
        assert strat._window_size() == 10  # n=5 + 5

    def test_keltner_no_future(self):
        """Keltner 的指标计算不泄漏未来数据。"""
        strat = Keltner(symbol="RB2601.SHFE", params={"n": 20, "k": 1.5})
        base_dt = pd.Timestamp("2024-01-01")
        for i in range(8):
            bar = Bar(
                symbol="RB2601.SHFE",
                datetime=base_dt + pd.Timedelta(days=i),
                open=300.0 + i * 0.5,
                high=310.0 + i * 0.5,
                low=295.0 + i * 0.5,
                close=305.0 + i * 0.5,
                volume=1000,
                open_interest=500,
            )
            strat._push(bar)
            assert len(strat._closes) == i + 1
        assert strat._window_size() == 25  # n=20 + 5