# -*- coding: utf-8 -*-
"""backtest_page 纯函数单元测试（无 Qt 依赖）。

覆盖：_pct / _default_dom_roll / _opt_combos
"""
from __future__ import annotations

import sys
import os

_PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJ_ROOT not in sys.path:
    sys.path.insert(0, _PROJ_ROOT)

from futures_quant.ui.backtest_page import (  # noqa: E402
    _pct, _default_dom_roll, _opt_combos,
)


# ---------------------------------------------------------------------------
# _pct
# ---------------------------------------------------------------------------
def test_pct_normal():
    """正常百分比格式化。"""
    assert _pct(0.1234) == "12.34%"
    assert _pct(0.0) == "0.00%"
    assert _pct(1.0) == "100.00%"


def test_pct_none():
    """None → “--”。"""
    assert _pct(None) == "--"


# ---------------------------------------------------------------------------
# _default_dom_roll
# ---------------------------------------------------------------------------
def test_default_dom_roll_config_dict_true():
    """config.get 返回 True 时返回 True。"""

    class Cfg:
        def get(self, k, default=False):
            return True

    assert _default_dom_roll(Cfg()) is True


def test_default_dom_roll_config_dict_false():
    """config.get 返回 False 时返回 False。"""

    class Cfg:
        def get(self, k, default=False):
            return False

    assert _default_dom_roll(Cfg()) is False


def test_default_dom_roll_config_attr():
    """config.backtest.enable_dominant_roll 属性路径。"""

    class Backtest:
        enable_dominant_roll = True

    class Cfg:
        backtest = Backtest()

    assert _default_dom_roll(Cfg()) is True


def test_default_dom_roll_none():
    """config=None 时回落 False。"""
    assert _default_dom_roll(None) is False


def test_default_dom_roll_invalid_config():
    """不支持的 config 类型回落 False。"""
    assert _default_dom_roll("not_a_config") is False


# ---------------------------------------------------------------------------
# _opt_combos
# ---------------------------------------------------------------------------
def test_opt_combos_unknown_strategy():
    """未注册策略返回 [{}]。"""
    assert _opt_combos("不存在的策略") == [{}]


def test_opt_combos_trend_following():
    """趋势跟踪：fast × slow × atr_period，受 MAX_OPT_COMBOS 上限。"""
    combos = _opt_combos("趋势跟踪")
    assert len(combos) == 40  # 6*7*5=210 > 40，应被均匀抽样到 40
    for c in combos:
        assert set(c.keys()) == {"fast", "slow", "atr_period"}


def test_opt_combos_breakout():
    """突破交易：period × atr_period，6*5=30 <= 40，全量返回。"""
    combos = _opt_combos("突破交易")
    assert len(combos) == 30
    for c in combos:
        assert set(c.keys()) == {"period", "atr_period"}


def test_opt_combos_grid():
    """网格交易：grid_step × grid_count，5*5=25 <= 40。"""
    combos = _opt_combos("网格交易")
    assert len(combos) == 25
    for c in combos:
        assert set(c.keys()) == {"grid_step", "grid_count"}


def test_opt_combo_values_types():
    """组合内值类型正确（int 保持 int，float 保持 float）。"""
    combos = _opt_combos("趋势跟踪")
    for c in combos:
        assert isinstance(c["fast"], int)
        assert isinstance(c["slow"], int)
        assert isinstance(c["atr_period"], int)
