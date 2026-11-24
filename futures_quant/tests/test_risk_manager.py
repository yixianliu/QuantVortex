"""风险管理器单元测试。

覆盖仓位限制、回撤检查、单笔亏损阈值等核心功能。
"""

from __future__ import annotations

import pytest

from futures_quant.core.risk_manager import RiskManager, calculate_atr_stop
from futures_quant.core.types import Direction, Offset


class TestRiskManager:
    """风险管理器核心功能测试。"""

    def test_init_default(self):
        """默认初始化，所有阈值为 None（不限制）。"""
        rml = RiskManager()
        assert rml.max_position_qty is None
        assert rml.max_drawdown_pct is None
        assert rml.daily_drawdown_pct is None
        assert rml.max_single_loss_pct is None
        assert rml.atr_stop_enabled is True
        assert rml.atr_stop_mult == 3.0

    def test_init_custom(self):
        """自定义参数初始化。"""
        rml = RiskManager(
            max_position_qty=10,
            max_drawdown_pct=0.10,
            daily_drawdown_pct=0.05,
            max_single_loss_pct=0.02,
            atr_stop_enabled=True,
            atr_stop_mult=2.0,
        )
        assert rml.max_position_qty == 10
        assert rml.max_drawdown_pct == 0.10
        assert rml.daily_drawdown_pct == 0.05
        assert rml.max_single_loss_pct == 0.02
        assert rml.atr_stop_mult == 2.0

    def test_check_position_limit_no_limit(self):
        """无仓位限制时应 always 通过。"""
        rml = RiskManager()
        rml._position_by_symbol["RB2601.SHFE"] = 5
        ok, msg = rml.check_position_limit("RB2601.SHFE", 5)
        assert ok is True

    def test_check_position_limit_exceed(self):
        """超过仓位限制应 False。"""
        rml = RiskManager(max_position_qty=10)
        rml._position_by_symbol["RB2601.SHFE"] = 8
        ok, msg = rml.check_position_limit("RB2601.SHFE", 5)  # 8+5=13 > 10
        assert ok is False
        assert "超限" in msg

    def test_check_drawdown_no_limit(self):
        """无回撤限制时应 always 通过。"""
        rml = RiskManager()
        ok, msg = rml.check_drawdown(equity=100.0, start_equity=100.0)
        assert ok is True

    def test_check_drawdown_exceed(self):
        """超过回撤限制应 False。"""
        rml = RiskManager(max_drawdown_pct=0.10)  # 10%
        ok, msg = rml.check_drawdown(equity=85.0, start_equity=100.0)  # dd=15%
        assert ok is False
        assert "超限" in msg

    def test_check_single_loss_no_limit(self):
        """无单笔亏损限制时应 always 通过。"""
        rml = RiskManager()
        ok, msg = rml.check_single_loss(
            entry_price=100.0, current_price=90.0, qty=1, multiplier=10
        )
        assert ok is True

    def test_check_single_loss_exceed(self):
        """超过单笔亏损限制应 False。"""
        rml = RiskManager(max_single_loss_pct=0.10)  # 10%
        ok, msg = rml.check_single_loss(
            entry_price=100.0, current_price=80.0, qty=1, multiplier=10
        )
        # loss = 20/100 = 20% > 10% -> False
        assert ok is False

    def test_calculate_atr_stop_long(self):
        """计算多头 ATR trailing stop。"""
        stop = calculate_atr_stop(
            entry_price=100.0,
            bar_close=95.0,
            atr=3.0,
            direction=Direction.LONG,
            mult=3.0,
        )
        # 多头止损：entry - mult*ATR = 100 - 9 = 91
        # 由于 bar_close(95) > stop(91) 且 bar_close < entry(100),
        # 返回 min(91, 95) = 91
        assert stop == 91.0

    def test_calculate_atr_stop_short(self):
        """计算空头 ATR trailing stop。"""
        stop = calculate_atr_stop(
            entry_price=100.0,
            bar_close=105.0,
            atr=3.0,
            direction=Direction.SHORT,
            mult=3.0,
        )
        # 空头止损：entry + mult*ATR = 100 + 9 = 109
        # 由于 bar_close(105) < stop(109) 且 bar_close > entry(100),
        # 返回 max(109, 105) = 109
        assert stop == 109.0

    def test_update_position_and_check(self):
        """更新持仓并检查限制。"""
        rml = RiskManager(max_position_qty=5)
        rml.update_position("RB2601.SHFE", 3)  # net=3
        ok, msg = rml.check_position_limit("RB2601.SHFE", 3)  # 3+3=6 > 5
        assert ok is False
        ok, msg = rml.check_position_limit("RB2601.SHFE", -1)  # 3+(-1)=2 <= 5
        assert ok is True