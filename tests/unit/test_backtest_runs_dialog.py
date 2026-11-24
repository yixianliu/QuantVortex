# -*- coding: utf-8 -*-
"""backtest_runs_dialog 纯函数单元测试（无 Qt 依赖）。

覆盖：registry_key / grid_preset / parse_grid_text / run_status_text /
replay_conclusion / _fmt_cell / _to_number / _pct / _num
"""
from __future__ import annotations

import sys
import os

_PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJ_ROOT not in sys.path:
    sys.path.insert(0, _PROJ_ROOT)

from futures_quant.ui.backtest_runs_dialog import (  # noqa: E402
    registry_key, grid_preset, parse_grid_text, run_status_text,
    replay_conclusion, _fmt_cell, _to_number, _pct, _num,
)


# ---------------------------------------------------------------------------
# registry_key / grid_preset
# ---------------------------------------------------------------------------
def test_registry_key_known():
    """已注册策略返回对应 key。"""
    assert registry_key("TrendFollowing") == "trend_following"
    assert registry_key("Breakout") == "breakout"
    assert registry_key("Grid") == "grid"
    assert registry_key("Martingale") == "martingale"
    assert registry_key("MeanReversion") == "mean_reversion"


def test_registry_key_unknown():
    """未注册策略（如套利）返回 None。"""
    assert registry_key("CalendarSpread") is None
    assert registry_key(None) is None
    assert registry_key("") is None


def test_grid_preset_known():
    """已注册策略返回非空示例文本。"""
    assert grid_preset("TrendFollowing") == "fast=5,10,20\nslow=30,60,90"
    assert grid_preset("Breakout") == "period=10,20,30"


def test_grid_preset_unknown():
    """未注册策略返回空串。"""
    assert grid_preset("CalendarSpread") == ""
    assert grid_preset(None) == ""


# ---------------------------------------------------------------------------
# parse_grid_text
# ---------------------------------------------------------------------------
def test_parse_grid_text_basic():
    """基础解析：key=v1,v2,v2 格式。"""
    grid = parse_grid_text("fast=5,10,20\nslow=30,60,90")
    assert grid == {"fast": [5, 10, 20], "slow": [30, 60, 90]}


def test_parse_grid_text_colon_separator():
    """支持 key: v1,v2 写法。"""
    grid = parse_grid_text("period: 10,20,30")
    assert grid == {"period": [10, 20, 30]}


def test_parse_grid_text_mixed_types():
    """值自动推断 int / float / str。"""
    grid = parse_grid_text("multiplier=1.5,2.0\ndirection=long,short")
    assert grid == {"multiplier": [1.5, 2.0], "direction": ["long", "short"]}


def test_parse_grid_text_comments_and_blank_lines():
    """空行与 # 注释被忽略。"""
    grid = parse_grid_text("# 注释\n\nfast=5,10\n# 再注释\nslow=20")
    assert grid == {"fast": [5, 10], "slow": [20]}


def test_parse_grid_text_duplicate_key():
    """同一 key 重复出现应报错。"""
    try:
        parse_grid_text("fast=5,10\nfast=20,30")
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "重复出现" in str(e)


def test_parse_grid_text_empty_value():
    """空值应报错。（key= 后无有效值，如 key=, 其他=1）"""
    try:
        parse_grid_text("fast=,\nslow=20")
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "没有候选值" in str(e)


def test_parse_grid_text_empty_grid():
    """全空/全注释应报错。"""
    try:
        parse_grid_text("# 只有注释\n")
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "参数网格为空" in str(e)


def test_parse_grid_text_malformed_line():
    """格式错误的行应报错并带行号。"""
    try:
        parse_grid_text("fast=5,10\nbadline\nslow=20")
        assert False, "应抛出 ValueError"
    except ValueError as e:
        assert "第 2 行格式错误" in str(e)


# ---------------------------------------------------------------------------
# run_status_text
# ---------------------------------------------------------------------------
def test_run_status_text_stale():
    """is_stale=1 时返回“参数口径已变更”。"""
    assert "参数口径已变更" in run_status_text({"is_stale": 1})


def test_run_status_text_no_fingerprint():
    """无数据指纹时返回“老记录无指纹”。"""
    assert "老记录无指纹" in run_status_text({"is_stale": 0})


def test_run_status_text_complete():
    """完整记录返回“追溯完整”。"""
    assert "追溯完整" in run_status_text({"is_stale": 0, "data_fingerprint": "abc123"})


# ---------------------------------------------------------------------------
# replay_conclusion
# ---------------------------------------------------------------------------
def test_replay_conclusion_stale():
    """stale 时即使 ok 也只作审计，不给“通过”。"""
    text, kind = replay_conclusion({"ok": True, "checks": [{"name": "a", "ok": True}]}, stale=True)
    assert "审计" in text
    assert kind == "warning"


def test_replay_conclusion_all_ok():
    """7 项全部一致返回成功。"""
    checks = [{"name": n, "ok": True} for n in range(7)]
    text, kind = replay_conclusion({"ok": True, "checks": checks}, stale=False)
    assert "一致" in text
    assert kind == "success"


def test_replay_conclusion_some_bad():
    """部分不一致列出哪一项。"""
    checks = [
        {"name": "params_hash", "ok": True},
        {"name": "data_fingerprint", "ok": False},
        {"name": "run_id", "ok": True},
    ]
    text, kind = replay_conclusion({"ok": False, "checks": checks}, stale=False)
    assert "不一致" in text
    assert "参数指纹哈希" not in text  # CHECK_LABELS 映射：params_hash -> 参数快照哈希
    assert kind == "danger"


# ---------------------------------------------------------------------------
# _fmt_cell
# ---------------------------------------------------------------------------
def test_fmt_cell_none():
    """None / 空字符串 → “—”。"""
    assert _fmt_cell(None) == "—"
    assert _fmt_cell("") == "—"


def test_fmt_cell_short():
    """短文本原样返回。"""
    assert _fmt_cell("abc") == "abc"


def test_fmt_cell_long():
    """长哈希截断但保留首尾。"""
    long_hash = "a" * 80
    result = _fmt_cell(long_hash)
    assert len(result) <= 60
    assert result.startswith(long_hash[:26])
    assert result.endswith(long_hash[-8:])


# ---------------------------------------------------------------------------
# _to_number
# ---------------------------------------------------------------------------
def test_to_number_int():
    """整数字符串 → int。"""
    assert _to_number("42") == 42
    assert _to_number("-3") == -3


def test_to_number_float():
    """浮点字符串 → float。"""
    assert _to_number("1.5") == 1.5
    assert _to_number("-2.75") == -2.75


def test_to_number_str():
    """非数字原样返回字符串。"""
    assert _to_number("long") == "long"


# ---------------------------------------------------------------------------
# _pct / _num
# ---------------------------------------------------------------------------
def test_pct():
    """百分比格式化。"""
    assert _pct(0.1234) == "+12.34%"
    assert _pct(None) == "—"
    assert _pct("abc") == "—"


def test_num():
    """数值格式化。"""
    assert _num(3.14159) == "3.14"
    assert _num(None) == "—"
    assert _num("abc") == "—"
