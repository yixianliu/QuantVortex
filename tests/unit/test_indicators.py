"""指标层单元测试（futures_quant/core/indicators.py）。

覆盖：
    - sma_last：正常计算、历史不足返回 nan；
    - atr_last：TR 计算正确、历史不足返回 nan；
    - donchian_last：上轨/下轨计算、排除当前 bar、历史不足；
    - bollinger_last：中轨/上轨/下轨、历史不足；
    - rsi_last：正常区间、全涨返回 100、全跌返回 0（g==0）、历史不足返回 50；
    - cci_last：正常计算、方差为 0 返回 0；
    - macd_last：MACD/信号线/柱状图、历史不足返回 (0,0,0)；
    - roc_last：变化率计算、历史不足返回 nan；
    - willr_last：%R 计算、最高=最低返回 -50；
    - stoch_last：K/D 计算、最高=最低返回 (50,50)；
    - adx_last：返回占位值 20；
    - sar_last：返回最后一根低价；
    - obv_last / vwap_last：占位返回 0。

设计原则：纯函数、无状态，仅传入历史时点数据，杜绝未来函数。
"""

from __future__ import annotations

import math

from futures_quant.core.indicators import (
    adx_last,
    atr_last,
    bollinger_last,
    cci_last,
    donchian_last,
    macd_last,
    obv_last,
    roc_last,
    rsi_last,
    sar_last,
    sma_last,
    stoch_last,
    vwap_last,
    willr_last,
)


# ---------------------------------------------------------------------------
# sma_last
# ---------------------------------------------------------------------------

def test_sma_last_normal():
    """sma_last：最后 period 个值的算术平均。"""
    seq = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert sma_last(seq, 3) == (3.0 + 4.0 + 5.0) / 3


def test_sma_last_insufficient_history():
    """sma_last：历史不足 period 时返回 nan。"""
    assert math.isnan(sma_last([1.0, 2.0], 5))


def test_sma_last_exact_period():
    """sma_last：长度恰好等于 period 时返回全部平均。"""
    seq = [10.0, 20.0, 30.0]
    assert sma_last(seq, 3) == 20.0


# ---------------------------------------------------------------------------
# atr_last
# ---------------------------------------------------------------------------

def test_atr_last_normal():
    """atr_last：基于最近 period 个 TR 的平均。"""
    highs = [10.0, 11.0, 12.0, 13.0, 14.0]
    lows = [9.0, 10.0, 11.0, 12.0, 13.0]
    closes = [9.5, 10.5, 11.5, 12.5, 13.5]
    # period=2，取最后 3 根计算 2 个 TR：
    # i=1: max(11-10, |11-9.5|, |10-9.5|) = max(1, 1.5, 0.5) = 1.5
    # i=2: max(12-11, |12-10.5|, |11-10.5|) = max(1, 1.5, 0.5) = 1.5
    assert atr_last(highs, lows, closes, period=2) == 1.5


def test_atr_last_insufficient_history():
    """atr_last：收盘价不足 period+1 时返回 nan。"""
    assert math.isnan(atr_last([1.0], [1.0], [1.0], period=14))


def test_atr_last_gap_up():
    """atr_last：跳空时 TR 取高-low 仍正确。"""
    highs = [10.0, 20.0]
    lows = [9.0, 19.0]
    closes = [9.5, 19.5]
    # period=1，TR = max(20-19, |20-9.5|, |19-9.5|) = max(1, 10.5, 9.5) = 10.5
    assert atr_last(highs, lows, closes, period=1) == 10.5


# ---------------------------------------------------------------------------
# donchian_last
# ---------------------------------------------------------------------------

def test_donchian_last_normal():
    """donchian_last：窗口内最高/最低价，排除当前 bar。"""
    highs = [10.0, 12.0, 11.0, 14.0, 13.0]
    lows = [9.0, 8.0, 10.0, 12.0, 11.0]
    upper, lower = donchian_last(highs, lows, period=3)
    # 取最后 4 根排除当前：历史窗口 highs[1:4]=[12,11,14]（排除当前13），max=14
    # 实际：_tail(highs,4)=[12,11,14,13]，upper=max([12,11,14])=14
    # _tail(lows,4)=[8,10,12,11]，lower=min([8,10,12])=8
    assert upper == 14.0
    assert lower == 8.0


def test_donchian_last_insufficient_history():
    """donchian_last：历史不足 period+1 时返回 (nan, nan)。"""
    upper, lower = donchian_last([1.0, 2.0], [1.0, 2.0], period=5)
    assert math.isnan(upper) and math.isnan(lower)


# ---------------------------------------------------------------------------
# bollinger_last
# ---------------------------------------------------------------------------

def test_bollinger_last_normal():
    """bollinger_last：中轨=均值，上轨=中轨+k*std，下轨=中轨-k*std。"""
    closes = [10.0, 20.0, 30.0, 40.0, 50.0]
    mid, up, dn = bollinger_last(closes, period=5, num_std=2.0)
    mean = 30.0
    var = ((10-30)**2 + (20-30)**2 + (30-30)**2 + (40-30)**2 + (50-30)**2) / 5
    sd = var**0.5
    assert mid == mean
    assert up == mean + 2.0 * sd
    assert dn == mean - 2.0 * sd


def test_bollinger_last_insufficient_history():
    """bollinger_last：历史不足 period 时返回 (nan, nan, nan)。"""
    mid, up, dn = bollinger_last([1.0, 2.0], period=5)
    assert math.isnan(mid) and math.isnan(up) and math.isnan(dn)


# ---------------------------------------------------------------------------
# rsi_last
# ---------------------------------------------------------------------------

def test_rsi_last_normal():
    """rsi_last：Wilder 式均值，0-100 区间。"""
    closes = [44, 44.34, 44.09, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08,
              45.89, 46.03, 45.61, 46.28, 46.28]
    rsi = rsi_last(closes, period=14)
    assert 0.0 <= rsi <= 100.0


def test_rsi_last_all_gain():
    """rsi_last：全上涨时 losses=0，g>0 返回 100。"""
    closes = [10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0,
              20.0, 21.0, 22.0, 23.0, 24.0]
    assert rsi_last(closes, period=14) == 100.0


def test_rsi_last_all_loss():
    """rsi_last：全下跌时 g=0，rs=0，100 - 100/(1+0) = 0。"""
    closes = [24.0, 23.0, 22.0, 21.0, 20.0, 19.0, 18.0, 17.0, 16.0, 15.0,
              14.0, 13.0, 12.0, 11.0, 10.0]
    assert rsi_last(closes, period=14) == 0.0


def test_rsi_last_insufficient_history():
    """rsi_last：历史不足 period+1 时返回中性 50。"""
    assert rsi_last([10.0, 11.0], period=14) == 50.0


# ---------------------------------------------------------------------------
# cci_last
# ---------------------------------------------------------------------------

def test_cci_last_normal():
    """cci_last：基于典型价格，返回有限值。"""
    highs = [10.0] * 20
    lows = [9.0] * 20
    closes = [9.5] * 20
    cci = cci_last(highs, lows, closes, period=20)
    assert isinstance(cci, float)


def test_cci_last_zero_variance():
    """cci_last：典型价格方差为 0 时返回 0。"""
    highs = [10.0] * 20
    lows = [10.0] * 20
    closes = [10.0] * 20
    assert cci_last(highs, lows, closes, period=20) == 0.0


def test_cci_last_insufficient_history():
    """cci_last：历史不足 period 时返回 0。"""
    assert cci_last([1.0] * 5, [1.0] * 5, [1.0] * 5, period=20) == 0.0


# ---------------------------------------------------------------------------
# macd_last
# ---------------------------------------------------------------------------

def test_macd_last_normal():
    """macd_last：返回 (macd_line, signal_line, histogram)。"""
    closes = [i + 1 for i in range(40)]
    macd, signal, hist = macd_last(closes)
    assert isinstance(macd, float)
    assert isinstance(signal, float)
    assert isinstance(hist, float)
    assert hist == macd - signal


def test_macd_last_insufficient_history():
    """macd_last：历史不足 slow+signal 时返回 (0,0,0)。"""
    assert macd_last([1.0, 2.0]) == (0.0, 0.0, 0.0)


# ---------------------------------------------------------------------------
# roc_last
# ---------------------------------------------------------------------------

def test_roc_last_normal():
    """roc_last：(当前 - N周期前) / N周期前 * 100。"""
    closes = [100.0] * 12 + [110.0]
    assert roc_last(closes, period=12) == 10.0


def test_roc_last_insufficient_history():
    """roc_last：历史不足 period+1 时返回 nan。"""
    assert math.isnan(roc_last([1.0] * 5, period=12))


# ---------------------------------------------------------------------------
# willr_last
# ---------------------------------------------------------------------------

def test_willr_last_normal():
    """willr_last：(最高 - 收盘) / (最高 - 最低) * -100。"""
    highs = [10.0] * 14
    lows = [8.0] * 14
    closes = [9.0] * 14
    assert willr_last(highs, lows, closes, period=14) == -50.0


def test_willr_last_high_equals_low():
    """willr_last：最高=最低时返回 -50。"""
    highs = [10.0] * 14
    lows = [10.0] * 14
    closes = [10.0] * 14
    assert willr_last(highs, lows, closes, period=14) == -50.0


def test_willr_last_insufficient_history():
    """willr_last：历史不足 period 时返回 nan。"""
    assert math.isnan(willr_last([1.0] * 5, [1.0] * 5, [1.0] * 5, period=14))


# ---------------------------------------------------------------------------
# stoch_last
# ---------------------------------------------------------------------------

def test_stoch_last_normal():
    """stoch_last：K/D 在 0-100 区间。"""
    highs = [10.0] * 14
    lows = [8.0] * 14
    closes = [9.0] * 14
    k, d = stoch_last(highs, lows, closes, k_period=14)
    assert k == 50.0
    assert d == 50.0


def test_stoch_last_high_equals_low():
    """stoch_last：最高=最低时返回 (50, 50)。"""
    highs = [10.0] * 14
    lows = [10.0] * 14
    closes = [10.0] * 14
    k, d = stoch_last(highs, lows, closes, k_period=14)
    assert k == 50.0
    assert d == 50.0


def test_stoch_last_insufficient_history():
    """stoch_last：历史不足 k_period 时返回 (nan, nan)。"""
    k, d = stoch_last([1.0] * 5, [1.0] * 5, [1.0] * 5, k_period=14)
    assert math.isnan(k) and math.isnan(d)


# ---------------------------------------------------------------------------
# adx_last / sar_last / obv_last / vwap_last（真实算法）
# ---------------------------------------------------------------------------

def test_adx_last_normal():
    """adx_last：趋势行情下 ADX 应在 0-100 区间且为有限值。"""
    # 构造一段上涨趋势：高开低走，整体上移
    highs = [100.0 + i * 0.5 + (0.1 if i % 3 == 0 else 0.0) for i in range(30)]
    lows = [99.0 + i * 0.5 - (0.1 if i % 3 == 0 else 0.0) for i in range(30)]
    closes = [99.5 + i * 0.5 for i in range(30)]
    adx = adx_last(highs, lows, closes, period=14)
    assert 0.0 <= adx <= 100.0
    assert not math.isnan(adx)


def test_adx_last_insufficient_history():
    """adx_last：数据不足 period*2+1 时返回 nan。"""
    assert math.isnan(adx_last([1.0] * 10, [1.0] * 10, [1.0] * 10, period=14))


def test_sar_last_uptrend():
    """sar_last：单边上涨时 SAR 应低于当前价且随价格上移。"""
    highs = [10.0 + i * 0.5 for i in range(10)]
    lows = [9.0 + i * 0.5 for i in range(10)]
    sar = sar_last(highs, lows)
    assert not math.isnan(sar)
    assert sar < lows[-1]  # 上涨趋势下 SAR 在价格下方


def test_sar_last_empty():
    """sar_last：空序列返回 nan。"""
    assert math.isnan(sar_last([], []))


def test_sar_last_insufficient_history():
    """sar_last：少于 2 根数据返回 nan。"""
    assert math.isnan(sar_last([1.0], [1.0]))


def test_obv_last_up_then_down():
    """obv_last：涨时累加量，跌时累减量，持平时不变。"""
    closes = [10.0, 11.0, 11.0, 10.0, 10.0, 9.0]
    volumes = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0]
    # OBV[0] = 100
    # i=1: close 11 > 10 -> 100 + 200 = 300
    # i=2: close 11 == 11 -> 300 (不变)
    # i=3: close 10 < 11 -> 300 - 400 = -100
    # i=4: close 10 == 10 -> -100 (不变)
    # i=5: close 9 < 10 -> -100 - 600 = -700
    assert obv_last(closes, volumes) == -700.0


def test_obv_last_empty():
    """obv_last：空序列返回 0。"""
    assert obv_last([], []) == 0.0


def test_obv_last_single_bar():
    """obv_last：单根 bar 时 OBV = volume[0]。"""
    assert obv_last([10.0], [100.0]) == 100.0


def test_vwap_last_normal():
    """vwap_last：加权平均价 = sum(tp*vol) / sum(vol)。"""
    highs = [10.0, 11.0, 12.0]
    lows = [9.0, 10.0, 11.0]
    closes = [9.5, 10.5, 11.5]
    volumes = [100.0, 200.0, 300.0]
    # tp = [(10+9+9.5)/3, (11+10+10.5)/3, (12+11+11.5)/3]
    #    = [9.5, 10.5, 11.5]
    # vwap = (9.5*100 + 10.5*200 + 11.5*300) / (100+200+300)
    #      = (950 + 2100 + 3450) / 600 = 6500 / 600 = 10.8333...
    expected = (9.5 * 100 + 10.5 * 200 + 11.5 * 300) / 600.0
    assert abs(vwap_last(highs, lows, closes, volumes) - expected) < 1e-9


def test_vwap_last_zero_volume():
    """vwap_last：成交量总和为 0 时返回 nan。"""
    assert math.isnan(vwap_last([1.0], [1.0], [1.0], [0.0]))


def test_vwap_last_empty():
    """vwap_last：空序列返回 nan。"""
    assert math.isnan(vwap_last([], [], [], []))
