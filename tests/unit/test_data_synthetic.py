# -*- coding: utf-8 -*-
"""data/synthetic.py 单元测试。

覆盖：universe_code，generate_bars，resample_bars，SyntheticFeed。
"""

from __future__ import annotations

import pandas as pd

from futures_quant.data.synthetic import (
    SyntheticFeed,
    generate_bars,
    resample_bars,
    universe_code,
)


# ---------------------------------------------------------------------------
# universe_code
# ---------------------------------------------------------------------------
def test_universe_code_single():
    assert universe_code("rb2410") == "RB"


def test_universe_code_with_exchange():
    assert universe_code("rb2410.SHFE") == "RB"


def test_universe_code_stock_index():
    assert universe_code("IF2601") == "IF"


def test_unicode_code_lowercase():
    assert universe_code("i.DCE") == "I"


def test_universe_code_unknown():
    # universe_code 只提取字母前缀，不校验是否在宇宙列表中；
    # "PD" 不在 FUTURES_UNIVERSE，但字母前缀仍可被提取为 "PD"
    assert universe_code("PD") == "PD"


# ---------------------------------------------------------------------------
# generate_bars
# ---------------------------------------------------------------------------
def test_generate_bars_columns():
    df = generate_bars("rb2410.SHFE", n=100, seed=42)
    expected_cols = {"datetime", "open", "high", "low", "close", "volume", "open_interest"}
    assert expected_cols.issubset(set(df.columns)), f"缺失列: {expected_cols - set(df.columns)}"


def test_generate_bars_deterministic():
    df1 = generate_bars("rb2410.SHFE", n=100, seed=42)
    df2 = generate_bars("rb2410.SHFE", n=100, seed=42)
    pd.testing.assert_frame_equal(df1, df2)


def test_generate_bars_different_seed():
    df1 = generate_bars("rb2410.SHFE", n=100, seed=1)
    df2 = generate_bars("rb2410.SHFE", n=100, seed=2)
    assert not df1["close"].equals(df2["close"])


def test_generate_bars_row_count():
    df = generate_bars("rb2410.SHFE", n=50, seed=42)
    assert len(df) == 50


def test_generate_bars_ohlc_valid():
    """K线 OHLC 关系合法：high >= open/close, low <= open/close."""
    df = generate_bars("rb2410.SHFE", n=100, seed=42)
    assert (df["high"] >= df["open"]).all()
    assert (df["high"] >= df["close"]).all()
    assert (df["low"] <= df["open"]).all()
    assert (df["low"] <= df["close"]).all()
    assert (df["volume"] > 0).all()


def test_generate_bars_modes():
    for mode in ("trend", "range", "mixed"):
        df = generate_bars("rb2410.SHFE", n=100, seed=42, mode=mode)
        assert len(df) == 100


# ---------------------------------------------------------------------------
# resample_bars
# ---------------------------------------------------------------------------
def test_resample_bars_1d_to_5d():
    df_daily = generate_bars("rb2410.SHFE", n=200, freq="1D", seed=42)
    df_5d = resample_bars(df_daily, "5D")
    assert len(df_5d) <= len(df_daily)
    expected_cols = {"datetime", "open", "high", "low", "close", "volume", "open_interest"}
    assert expected_cols.issubset(set(df_5d.columns))


def test_resample_bars_ohlc_valid():
    df_daily = generate_bars("rb2410.SHFE", n=200, freq="1D", seed=42)
    df_w = resample_bars(df_daily, "1W")
    assert (df_w["high"] >= df_w["open"]).all()
    assert (df_w["high"] >= df_w["close"]).all()
    assert (df_w["low"] <= df_w["open"]).all()
    assert (df_w["low"] <= df_w["close"]).all()


# ---------------------------------------------------------------------------
# SyntheticFeed
# ---------------------------------------------------------------------------
def test_synthetic_feed_get_history():
    feed = SyntheticFeed()
    df = feed.get_history("rb2410.SHFE", "2020-01-01", "2020-12-31", "1D")
    assert df is not None
    assert not df.empty
    assert "datetime" in df.columns
    assert "close" in df.columns


def test_synthetic_feed_deterministic():
    feed1 = SyntheticFeed()
    feed2 = SyntheticFeed()
    df1 = feed1.get_history("rb2410.SHFE", "2020-01-01", "2020-12-31", "1D")
    df2 = feed2.get_history("rb2410.SHFE", "2020-01-01", "2020-12-31", "1D")
    pd.testing.assert_frame_equal(df1, df2)


def test_synthetic_feed_different_symbols():
    feed = SyntheticFeed()
    df1 = feed.get_history("rb2410.SHFE", "2020-01-01", "2020-12-31", "1D")
    df2 = feed.get_history("cu2406.SHFE", "2020-01-01", "2020-12-31", "1D")
    assert not df1["close"].equals(df2["close"])


def test_synthetic_feed_date_filter():
    feed = SyntheticFeed()
    df = feed.get_history("rb2410.SHFE", "2020-06-01", "2020-06-30", "1D")
    assert not df.empty
    assert (df["datetime"] >= pd.Timestamp("2020-06-01")).all()
    assert (df["datetime"] <= pd.Timestamp("2020-06-30")).all()


def test_synthetic_feed_minute_period():
    feed = SyntheticFeed()
    # 1m 行情从 2024-01-01 开始生成，日期范围需与数据生成区间重叠
    df = feed.get_history("rb2410.SHFE", "2024-01-01", "2024-01-02", "1m")
    assert df is not None
    assert not df.empty


def test_synthetic_feed_get_recent():
    feed = SyntheticFeed()
    df = feed.get_recent("rb2410.SHFE", "1m", limit=10)
    assert len(df) == 10
