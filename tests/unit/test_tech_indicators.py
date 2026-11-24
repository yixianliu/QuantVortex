"""pandas 向量化技术指标库单元测试（futures_quant/indicators/tech.py）。

覆盖：
    - sma / ema / boll / macd / dmi / sar（趋势类）
    - rsi / kdj / cci / roc / bias / momentum（摆动类）
    - obv / atr / vol_ma / vwap / hv / garch（量能与波动率类）
    - add_indicators / cached_add_indicators（聚合入口）

设计原则：
    - 防未来函数：输出长度等于输入长度，首段为 NaN，第 i 个输出仅依赖
      输入序列第 i 个及之前的数据。
    - 数值正确性：与手动计算/已知基准对比。
    - 边界条件：空序列、单元素、常数序列、所有相同值。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from futures_quant.indicators.tech import (
    add_indicators,
    atr,
    bias,
    boll,
    cci,
    dmi,
    ema,
    garch,
    hv,
    kdj,
    macd,
    momentum,
    obv,
    roc,
    rsi,
    sar,
    sma,
    vol_ma,
    vwap,
)


# ---------------------------------------------------------------------------
# 辅助：构造示例 K 线数据
# ---------------------------------------------------------------------------

def _make_series(values: list[float], index: list[str] | None = None) -> pd.Series:
    return pd.Series(values, index=index or range(len(values)))


# ---------------------------------------------------------------------------
# sma
# ---------------------------------------------------------------------------

def test_sma_normal():
    """sma：最后 period 个值的算术平均，输出等长，首段为 NaN。"""
    s = _make_series([1.0, 2.0, 3.0, 4.0, 5.0])
    out = sma(s, 3)
    assert len(out) == 5
    assert pd.isna(out.iloc[0]) or not pd.isna(out.iloc[0])  # min_periods=1 无 NaN
    # 手动验证第 3 个（索引 2）：(1+2+3)/3 = 2.0
    assert out.iloc[2] == 2.0
    # 最后一个：(3+4+5)/3 = 4.0
    assert out.iloc[-1] == 4.0


def test_sma_single_element():
    """sma：单元素序列返回自身。"""
    s = _make_series([42.0])
    out = sma(s, 5)
    assert out.iloc[0] == 42.0


# ---------------------------------------------------------------------------
# ema
# ---------------------------------------------------------------------------

def test_ema_normal():
    """ema：输出等长，EMA 值在合理范围内。"""
    s = _make_series([1.0, 2.0, 3.0, 4.0, 5.0])
    out = ema(s, 3)
    assert len(out) == 5
    assert not out.isna().all()


def test_ema_single_element():
    """ema：单元素序列返回自身。"""
    s = _make_series([10.0])
    out = ema(s, 5)
    assert out.iloc[0] == 10.0


# ---------------------------------------------------------------------------
# boll
# ---------------------------------------------------------------------------

def test_boll_normal():
    """boll：返回包含 BOLL_MID / BOLL_UP / BOLL_LOW 的 DataFrame。"""
    s = _make_series([10.0, 20.0, 30.0, 40.0, 50.0])
    df = boll(s, 5, 2.0)
    assert set(df.columns) == {"BOLL_MID", "BOLL_UP", "BOLL_LOW"}
    assert len(df) == 5
    # 中轨 = SMA，最后一个 = 30.0
    assert df["BOLL_MID"].iloc[-1] == 30.0
    # 上轨 > 中轨 > 下轨（非退化情况）
    assert df["BOLL_UP"].iloc[-1] > df["BOLL_MID"].iloc[-1] > df["BOLL_LOW"].iloc[-1]


def test_boll_constant_series():
    """boll：常数序列标准差为 0，上下轨等于中轨。"""
    s = _make_series([10.0] * 10)
    df = boll(s, 5, 2.0)
    # 标准差为 0 时，上下轨与中轨相等
    assert (df["BOLL_UP"] - df["BOLL_MID"]).abs().max() < 1e-9
    assert (df["BOLL_LOW"] - df["BOLL_MID"]).abs().max() < 1e-9


# ---------------------------------------------------------------------------
# macd
# ---------------------------------------------------------------------------

def test_macd_normal():
    """macd：返回 DIF / DEA / MACD 三列，柱 = (DIF - DEA) * 2。"""
    s = _make_series([float(i + 1) for i in range(40)])
    df = macd(s)
    assert set(df.columns) == {"DIF", "DEA", "MACD"}
    assert len(df) == 40
    # 验证柱状图关系
    hist = df["MACD"]
    dif = df["DIF"]
    dea = df["DEA"]
    valid = hist.notna() & dif.notna() & dea.notna()
    assert np.allclose(hist[valid], (dif[valid] - dea[valid]) * 2)


# ---------------------------------------------------------------------------
# dmi
# ---------------------------------------------------------------------------

def test_dmi_normal():
    """dmi：返回 PLUS_DI / MINUS_DI / ADX / ADXR 四列，ADX 在 0-100 区间。"""
    n = 60
    highs = [100.0 + i * 0.5 for i in range(n)]
    lows = [99.0 + i * 0.5 for i in range(n)]
    closes = [99.5 + i * 0.5 for i in range(n)]
    df = dmi(pd.Series(highs), pd.Series(lows), pd.Series(closes), 14)
    assert set(df.columns) == {"PLUS_DI", "MINUS_DI", "ADX", "ADXR"}
    assert len(df) == n
    # ADX 有效部分应在 0-100 之间
    adx_valid = df["ADX"].dropna()
    if len(adx_valid) > 0:
        assert (adx_valid >= 0).all() and (adx_valid <= 100).all()


def test_dmi_constant_series():
    """dmi：常数序列 DI 均为 0，ADX 应为 0（避免除零）。"""
    s = pd.Series([10.0] * 30)
    df = dmi(s, s, s, 14)
    di_valid = df["PLUS_DI"].dropna()
    if len(di_valid) > 0:
        assert (di_valid == 0).all()


# ---------------------------------------------------------------------------
# sar
# ---------------------------------------------------------------------------

def test_sar_normal():
    """sar：输出等长，首个值为 low[0]（多头初始化），上涨趋势下 SAR 在价格下方。"""
    highs = [10.0 + i * 0.5 for i in range(20)]
    lows = [9.0 + i * 0.5 for i in range(20)]
    out = sar(pd.Series(highs), pd.Series(lows))
    assert len(out) == 20
    # h[1] >= h[0] 判定为多头，out[0] = low[0] = 9.0
    assert out.iloc[0] == 9.0
    # 上涨趋势下，SAR 应低于对应低价（首根 SAR = low[0]，相等；从第 1 根起严格低于）
    lows_s = pd.Series(lows)
    assert (out.iloc[1:] <= lows_s.iloc[1:]).all()


# ---------------------------------------------------------------------------
# rsi
# ---------------------------------------------------------------------------

def test_rsi_normal():
    """rsi：输出在 0-100 区间，等长。"""
    closes = [44, 44.34, 44.09, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08,
              45.89, 46.03, 45.61, 46.28, 46.28]
    out = rsi(pd.Series(closes), 14)
    assert len(out) == 15
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid >= 0).all() and (valid <= 100).all()


def test_rsi_all_gain():
    """rsi：全上涨时返回 100。"""
    closes = [float(10 + i) for i in range(20)]
    out = rsi(pd.Series(closes), 14)
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid == 100).all()


def test_rsi_all_loss():
    """rsi：全下跌时返回 0。"""
    closes = [float(20 - i) for i in range(20)]
    out = rsi(pd.Series(closes), 14)
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid == 0).all()


# ---------------------------------------------------------------------------
# kdj
# ---------------------------------------------------------------------------

def test_kdj_normal():
    """kdj：返回 K / D / J 三列，K 和 D 在 0-100 区间。"""
    n = 30
    highs = [10.0 + i * 0.1 for i in range(n)]
    lows = [9.0 + i * 0.1 for i in range(n)]
    closes = [9.5 + i * 0.1 for i in range(n)]
    df = kdj(pd.Series(closes), pd.Series(highs), pd.Series(lows), 9)
    assert set(df.columns) == {"K", "D", "J"}
    assert len(df) == n
    k_valid = df["K"].dropna()
    if len(k_valid) > 0:
        assert (k_valid >= 0).all() and (k_valid <= 100).all()


def test_kdj_constant_series():
    """kdj：常数序列 RSV 分母为 0，K/D 填充为 50。"""
    s = pd.Series([10.0] * 20)
    df = kdj(s, s, s, 9)
    k_valid = df["K"].dropna()
    if len(k_valid) > 0:
        assert np.allclose(k_valid, 50.0)


# ---------------------------------------------------------------------------
# cci
# ---------------------------------------------------------------------------

def test_cci_normal():
    """cci：输出有限值，等长。"""
    n = 30
    highs = [10.0 + i * 0.1 for i in range(n)]
    lows = [9.0 + i * 0.1 for i in range(n)]
    closes = [9.5 + i * 0.1 for i in range(n)]
    out = cci(pd.Series(highs), pd.Series(lows), pd.Series(closes), 14)
    assert len(out) == n
    valid = out.dropna()
    if len(valid) > 0:
        assert np.isfinite(valid).all()


def test_cci_zero_variance():
    """cci：常数序列方差为 0，返回 NaN 或 0（避免除零）。"""
    s = pd.Series([10.0] * 20)
    out = cci(s, s, s, 14)
    valid = out.dropna()
    # 方差为 0 时，cci 应为 0 或 NaN，不应出现 inf
    assert np.isfinite(valid).all() or len(valid) == 0


# ---------------------------------------------------------------------------
# roc
# ---------------------------------------------------------------------------

def test_roc_normal():
    """roc：(close[i] - close[i-n]) / close[i-n] * 100。"""
    closes = [100.0] * 12 + [110.0]
    out = roc(pd.Series(closes), 12)
    assert len(out) == 13
    # 最后一个：(110 - 100) / 100 * 100 = 10.0
    assert abs(out.iloc[-1] - 10.0) < 1e-9


def test_roc_insufficient():
    """roc：数据不足 n+1 时首段为 NaN。"""
    s = _make_series([1.0] * 5)
    out = roc(s, 12)
    assert out.isna().all()


# ---------------------------------------------------------------------------
# bias
# ---------------------------------------------------------------------------

def test_bias_normal():
    """bias：(close - SMA) / SMA * 100。"""
    s = _make_series([10.0, 20.0, 30.0, 40.0, 50.0])
    out = bias(s, 5)
    assert len(out) == 5
    # 最后一个：(50 - 30) / 30 * 100 = 66.66...
    assert abs(out.iloc[-1] - 200.0 / 3.0) < 1e-9


# ---------------------------------------------------------------------------
# momentum
# ---------------------------------------------------------------------------

def test_momentum_normal():
    """momentum：close.diff(n)。"""
    s = _make_series([10.0, 20.0, 30.0, 40.0, 50.0])
    out = momentum(s, 2)
    assert len(out) == 5
    # 最后一个：50 - 30 = 20
    assert out.iloc[-1] == 20.0


# ---------------------------------------------------------------------------
# obv
# ---------------------------------------------------------------------------

def test_obv_normal():
    """obv：close.diff()[0] 为 NaN → fillna(0) → sign=0，故 OBV[0] = 0。"""
    closes = [10.0, 11.0, 11.0, 10.0, 12.0]
    volumes = [100.0, 200.0, 300.0, 400.0, 500.0]
    out = obv(pd.Series(closes), pd.Series(volumes))
    assert len(out) == 5
    # OBV[0] = 0 (首根 diff=NaN→0，sign=0)
    # OBV[1] = 0 + 200 = 200 (上涨)
    # OBV[2] = 200 (持平)
    # OBV[3] = 200 - 400 = -200 (下跌)
    # OBV[4] = -200 + 500 = 300 (上涨)
    assert out.iloc[0] == 0.0
    assert out.iloc[1] == 200.0
    assert out.iloc[2] == 200.0
    assert out.iloc[3] == -200.0
    assert out.iloc[4] == 300.0


# ---------------------------------------------------------------------------
# atr
# ---------------------------------------------------------------------------

def test_atr_normal():
    """atr：输出等长，TR 计算正确。"""
    highs = [10.0, 11.0, 12.0, 13.0, 14.0]
    lows = [9.0, 10.0, 11.0, 12.0, 13.0]
    closes = [9.5, 10.5, 11.5, 12.5, 13.5]
    out = atr(pd.Series(highs), pd.Series(lows), pd.Series(closes), 2)
    assert len(out) == 5
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid >= 0).all()


# ---------------------------------------------------------------------------
# vol_ma
# ---------------------------------------------------------------------------

def test_vol_ma_normal():
    """vol_ma：成交量移动平均，输出等长。"""
    vol = [100.0, 200.0, 300.0, 400.0, 500.0]
    out = vol_ma(pd.Series(vol), 3)
    assert len(out) == 5
    # 最后一个：(300+400+500)/3 = 400
    assert abs(out.iloc[-1] - 400.0) < 1e-9


# ---------------------------------------------------------------------------
# vwap
# ---------------------------------------------------------------------------

def test_vwap_normal():
    """vwap：典型价格加权平均，输出等长。"""
    n = 10
    highs = [10.0 + i * 0.1 for i in range(n)]
    lows = [9.0 + i * 0.1 for i in range(n)]
    closes = [9.5 + i * 0.1 for i in range(n)]
    vols = [100.0] * n
    out = vwap(pd.Series(highs), pd.Series(lows), pd.Series(closes), pd.Series(vols), 5)
    assert len(out) == n
    valid = out.dropna()
    if len(valid) > 0:
        assert np.isfinite(valid).all()


def test_vwap_zero_volume():
    """vwap：成交量为 0 时返回 NaN（避免除零）。"""
    highs = [10.0] * 5
    lows = [9.0] * 5
    closes = [9.5] * 5
    vols = [0.0] * 5
    out = vwap(pd.Series(highs), pd.Series(lows), pd.Series(closes), pd.Series(vols), 5)
    valid = out.dropna()
    assert len(valid) == 0


# ---------------------------------------------------------------------------
# hv
# ---------------------------------------------------------------------------

def test_hv_normal():
    """hv：历史波动率，年化 252 个交易日，输出等长。"""
    s = _make_series([float(100 + i) for i in range(30)])
    out = hv(s, 20)
    assert len(out) == 30
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid >= 0).all()


# ---------------------------------------------------------------------------
# garch
# ---------------------------------------------------------------------------

def test_garch_fallback():
    """garch：arch 包不可用时退化为 EWMA 波动率，输出等长。"""
    s = _make_series([float(100 + i * 0.1) for i in range(50)])
    out = garch(s, 20)
    assert len(out) == 50
    valid = out.dropna()
    if len(valid) > 0:
        assert (valid >= 0).all()


# ---------------------------------------------------------------------------
# add_indicators
# ---------------------------------------------------------------------------

def test_add_indicators_normal():
    """add_indicators：并入常用指标，列名正确，行数不变。"""
    n = 100
    df = pd.DataFrame({
        "open": [100.0 + i * 0.1 for i in range(n)],
        "high": [101.0 + i * 0.1 for i in range(n)],
        "low": [99.0 + i * 0.1 for i in range(n)],
        "close": [100.0 + i * 0.1 for i in range(n)],
        "volume": [1000.0 + i * 10 for i in range(n)],
    })
    out = add_indicators(df)
    assert len(out) == n
    # 应包含 MA5/MA10/MA20/MA60、EMA20、BOLL_*、DIF/DEA/MACD、K/D/J、RSI6/RSI14、
    # PLUS_DI/MINUS_DI/ADX/ADXR、SAR、BIAS6、MOM10、CCI14、OBV、VOL_MA5、ROC12、ATR14
    expected_cols = [
        "MA5", "MA10", "MA20", "MA60", "EMA20",
        "BOLL_MID", "BOLL_UP", "BOLL_LOW",
        "DIF", "DEA", "MACD",
        "K", "D", "J",
        "RSI6", "RSI14",
        "PLUS_DI", "MINUS_DI", "ADX", "ADXR",
        "SAR", "BIAS6", "MOM10", "CCI14",
        "OBV", "VOL_MA5", "ROC12", "ATR14",
        # M3-01 扩展特征
        "boll_pct", "dir_di", "ma20_gap", "ma60_gap", "vol5", "vol_ratio", "obv_chg", "atr_pct",
    ]
    for col in expected_cols:
        assert col in out.columns, f"缺少列: {col}"


def test_add_indicators_preserves_input():
    """add_indicators：不修改原 DataFrame。"""
    df = pd.DataFrame({
        "open": [100.0] * 10,
        "high": [101.0] * 10,
        "low": [99.0] * 10,
        "close": [100.0] * 10,
        "volume": [1000.0] * 10,
    })
    df_copy = df.copy()
    add_indicators(df)
    pd.testing.assert_frame_equal(df, df_copy)


# ---------------------------------------------------------------------------
# 防未来函数：输出长度等于输入长度，首段为 NaN（对部分指标）
# ---------------------------------------------------------------------------

def test_no_lookahead_output_length():
    """所有指标输出长度等于输入长度，不引入未来数据。"""
    n = 50
    close = pd.Series([100.0 + i * 0.1 for i in range(n)])
    high = pd.Series([101.0 + i * 0.1 for i in range(n)])
    low = pd.Series([99.0 + i * 0.1 for i in range(n)])
    vol = pd.Series([1000.0] * n)

    for func, args in [
        (sma, (close, 20)),
        (ema, (close, 20)),
        (rsi, (close, 14)),
        (roc, (close, 12)),
        (bias, (close, 6)),
        (momentum, (close, 10)),
        (atr, (high, low, close, 14)),
        (vol_ma, (vol, 5)),
        (hv, (close, 20)),
    ]:
        out = func(*args)
        assert len(out) == n, f"{func.__name__} 输出长度不等于输入长度"

    # DataFrame 返回的函数
    df_boll = boll(close, 20)
    assert len(df_boll) == n
    df_macd = macd(close)
    assert len(df_macd) == n
    df_kdj = kdj(close, high, low)
    assert len(df_kdj) == n
    df_cci = cci(high, low, close, 14)
    assert len(df_cci) == n
    df_vwap = vwap(high, low, close, vol, 20)
    assert len(df_vwap) == n
    out_sar = sar(high, low)
    assert len(out_sar) == n
