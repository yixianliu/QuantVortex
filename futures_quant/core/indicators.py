"""技术指标库（纯 Python / 列表实现，零 pandas 运行期开销）。

设计要点：
    - 所有函数接受「已发生数据的有限尾部」（deque / list / ndarray 均可）；
    - 仅计算当前 bar 所需的最后一个值，复杂度为 O(window)，常数极小；
    - 回测主循环每根 bar 调用一次，整体复杂度为 O(n * window)，秒级跑完十万根；
    - 例外：macd_last 的 EMA 定义依赖完整历史，仍为 O(n)（未截断以保证数值一致）；
    - 不使用未来数据：唐奇安通道自动排除当前 bar（等价于 .shift(1)）。
如需替换为 TA-Lib 或 numpy 向量化实现，只需在本文件内替换函数体。
"""

from __future__ import annotations

from collections import deque
from typing import Sequence, Tuple


def _tail(seq: Sequence[float], count: int) -> list:
    """取序列尾部 count 个元素，避免 list(seq) 造成 O(n) 全量拷贝。

    list / tuple / ndarray 走切片（O(count)）；deque 不支持切片，改用右端
    负索引（``seq[i - count]``）逐元素取尾部，代价 O(count²) 次指针步进，
    但 count 通常 ≤ 百级，远优于 ``list(seq)`` 的 O(n) 全量转换——这正是
    回测主循环 O(n²) 的根因。调用方需保证 count <= len(seq)。
    """
    n = len(seq)
    if count <= 0:
        return []
    if count >= n:
        return list(seq)
    if isinstance(seq, deque):
        return [seq[i - count] for i in range(count)]
    return list(seq[n - count:])


def sma_last(seq: Sequence[float], period: int) -> float:
    """简单移动平均 SMA 的最后值。

    防未来函数：仅计算 seq 尾部 period 个元素的算术平均，不使用未来数据。

    参数:
        seq: 价格序列（时间递增）
        period: 移动平均周期

    返回:
        float —— SMA 最后值，数据不足时返回 float("nan")。
    """
    if len(seq) < period:
        return float("nan")
    w = _tail(seq, period)
    return sum(w) / period


def atr_last(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14
) -> float:
    """真实波幅 ATR 的最后值（基于最近 period 个真实波幅，简单算术平均）。

    防未来函数：第 i 根的 ATR 仅依赖 close[i] 及之前的 TR/历史数据，不回看未来。
    数据不足（len(closes) < period + 1）时返回 float("nan")。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        period: ATR 周期，默认 14

    返回:
        float —— ATR 最后值。
    """
    if len(closes) < period + 1:
        return float("nan")
    h = _tail(highs, period + 1)
    low = _tail(lows, period + 1)
    c = _tail(closes, period + 1)
    trs = []
    for i in range(1, period + 1):
        pc = c[i - 1]
        trs.append(max(h[i] - low[i], abs(h[i] - pc), abs(low[i] - pc)))
    return sum(trs) / period


def donchian_last(
    highs: Sequence[float], lows: Sequence[float], period: int = 20
) -> Tuple[float, float]:
    """唐奇安通道（上轨=窗口最高价，下轨=窗口最低价），**排除当前 bar**。

    返回 (upper, lower)，用于突破判断时避免用到「当前尚未收盘」的极值。
    """
    if len(highs) < period + 1 or len(lows) < period + 1:
        return float("nan"), float("nan")
    # 取最近 period+1 根（含当前），再排除最后一根（当前），即窗口内历史极值
    h = _tail(highs, period + 1)
    low = _tail(lows, period + 1)
    upper = max(h[:-1])
    lower = min(low[:-1])
    return upper, lower


def bollinger_last(
    closes: Sequence[float], period: int = 20, num_std: float = 2.0
) -> Tuple[float, float, float]:
    """布林带最后值，返回 (中轨, 上轨, 下轨)。

    防未来函数：仅使用 closes 尾部 period 个元素计算均值与标准差，不回看未来。
    数据不足时返回 (nan, nan, nan)。

    参数:
        closes: 收盘价序列（时间递增）
        period: 移动平均周期，默认 20
        num_std: 标准差倍数，默认 2.0

    返回:
        Tuple[float, float, float] —— (中轨, 上轨, 下轨)。
    """
    if len(closes) < period:
        return float("nan"), float("nan"), float("nan")
    w = _tail(closes, period)
    mean = sum(w) / period
    var = sum((x - mean) ** 2 for x in w) / period
    sd = var**0.5
    return mean, mean + num_std * sd, mean - num_std * sd


def rsi_last(closes: Sequence[float], period: int = 14) -> float:
    """相对强弱指标 RSI 的最后值（Wilder 式均值，数据不足时返回中性 50）。

    防未来函数：RSI 仅基于 closes 尾部 period+1 个元素的涨跌幅计算，不回看未来。

    参数:
        closes: 收盘价序列（时间递增）
        period: RSI 周期，默认 14

    返回:
        float —— RSI 最后值，范围 0-100；数据不足时返回 50.0（中性）。
    """
    if len(closes) < period + 1:
        return 50.0
    w = _tail(closes, period + 1)
    deltas = [w[i] - w[i - 1] for i in range(1, len(w))]
    gains = [d if d > 0 else 0.0 for d in deltas]
    losses = [-d if d < 0 else 0.0 for d in deltas]
    g = sum(gains) / period
    ls = sum(losses) / period
    if ls == 0:
        return 100.0 if g > 0 else 50.0
    rs = g / ls
    return 100.0 - 100.0 / (1.0 + rs)


def cci_last(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 20
) -> float:
    """顺势指标 CCI 的最后值（基于典型价格均值，超买超卖区间 ±100）。

    防未来函数：仅使用 high/low/closes 尾部 period 个元素计算典型价格及其均值/标准差，不回看未来。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        period: CCI 周期，默认 20

    返回:
        float —— CCI 最后值；数据不足或标准差为 0 时返回 0.0。
    """
    if len(closes) < period:
        return 0.0
    h = _tail(highs, period)
    low = _tail(lows, period)
    c = _tail(closes, period)
    tp = [(h[i] + low[i] + c[i]) / 3 for i in range(period)]
    ma = sum(tp) / period
    variance = sum((x - ma) ** 2 for x in tp) / period
    sd = variance**0.5
    if sd == 0:
        return 0.0
    return (tp[-1] - ma) / sd


def macd_last(
    closes: Sequence[float], fast_period: int = 12, slow_period: int = 26, signal_period: int = 9
) -> Tuple[float, float, float]:
    """MACD 指标：返回 (MACD 线, 信号线, 柱状图)。

    防未来函数：EMA 仅基于 closes 尾部历史数据递推，不使用未来数据。
    注意：EMA 定义依赖完整历史，内部对全量序列做一次 O(n) 遍历以保证数值一致。

    参数:
        closes: 收盘价序列（时间递增）
        fast_period: 快线 EMA 周期，默认 12
        slow_period: 慢线 EMA 周期，默认 26
        signal_period: 信号线 EMA 周期，默认 9

    返回:
        Tuple[float, float, float] —— (MACD 线, 信号线, 柱状图)。
    """
    c = list(closes)
    if len(c) < slow_period + signal_period:
        return 0.0, 0.0, 0.0

    # 计算 EMA（指数移动平均，递推）
    def ema(arr: Sequence[float], period: int) -> float:
        if len(arr) < period:
            return arr[-1] if arr else 0.0
        k = 2.0 / (period + 1)
        ema_val = sum(arr[:period]) / period
        for price in arr[period:]:
            ema_val = price + k * (ema_val - price)
        return ema_val

    macd_line = ema(c, fast_period) - ema(c, slow_period)
    signal_line = ema([macd_line], signal_period) if len(c) >= slow_period else macd_line
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


def roc_last(closes: Sequence[float], period: int = 12) -> float:
    """变化率 ROC：(当前收盘价 - N周期前收盘价) / N周期前收盘价 * 100。

    防未来函数：仅使用 closes 尾部 period+1 个元素，不回看未来。

    参数:
        closes: 收盘价序列（时间递增）
        period: ROC 周期，默认 12

    返回:
        float —— ROC 最后值（百分比），数据不足时返回 float("nan")。
    """
    if len(closes) < period + 1:
        return float("nan")
    w = _tail(closes, period + 1)
    return (w[-1] - w[0]) / w[0] * 100.0


def willr_last(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14
) -> float:
    """威廉姆斯 %R：(最高价 - 收盘价) / (最高价 - 最低价) * -100。

    防未来函数：仅使用 high/low/closes 尾部 period 个元素，不回看未来。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        period: 周期，默认 14

    返回:
        float —— Williams %R 最后值，范围 -100~0；最高=最低时返回 -50.0；数据不足时返回 float("nan")。
    """
    if len(closes) < period:
        return float("nan")
    h = _tail(highs, period)
    low = _tail(lows, period)
    highest_high = max(h)
    lowest_low = min(low)
    if highest_high == lowest_low:
        return -50.0
    return (highest_high - closes[-1]) / (highest_high - lowest_low) * -100.0


def stoch_last(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    k_period: int = 14,
    d_period: int = 3,
) -> Tuple[float, float]:
    """随机指标 KDJ 中的 K、D 值（最后值）。

    K = (当前收盘 - K周期最低价) / (K周期最高价 - K周期最低价) * 100；
    D 近似为 K 本身（纯 Python 单点版本不维护历史 K 序列，D=K 为简化处理）。

    防未来函数：仅使用 high/low/closes 尾部 k_period 个元素，不回看未来。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        k_period: K 线周期，默认 14
        d_period: D 线周期（本实现中未实际使用，保留参数以保持接口一致）

    返回:
        Tuple[float, float] —— (K, D)，数据不足时返回 (nan, nan)；最高=最低时 K=50.0。
    """
    if len(closes) < k_period:
        return float("nan"), float("nan")
    low = _tail(lows, k_period)
    h = _tail(highs, k_period)
    lowest_low = min(low)
    highest_high = max(h)
    if highest_high == lowest_low:
        k = 50.0
    else:
        k = (closes[-1] - lowest_low) / (highest_high - lowest_low) * 100.0
    # 纯 Python 单点版本不维护历史 K 序列，D 近似为 K 本身。
    d = k
    return k, d


def adx_last(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int = 14
) -> float:
    """平均方向指数 ADX（Wilder 平滑）。

    计算步骤：
        1) TR = max(high-low, |high-prev_close|, |low-prev_close|)
        2) +DM = high - prev_high 若上涨幅大于下跌幅且为正，否则 0
        3) -DM = prev_low - low 若下跌幅大于上涨幅且为正，否则 0
        4) Wilder 平滑 TR/+DM/-DM（首值为前 period 个和，后续 smoothed = prev - prev/period + cur）
        5) +DI = 100 * smoothed_+DM / smoothed_TR，-DI 同理
        6) DX = 100 * |+DI - -DI| / (+DI + -DI)
        7) ADX = 对 DX 再做 Wilder 平滑

    防未来函数：仅使用 high/low/closes 尾部 period*2+1 个元素，不回看未来。
    数据不足（len < period*2+1）时返回 float("nan")。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        period: ADX 周期，默认 14

    返回:
        float —— ADX 最后值，范围 0-100，数值越大表示趋势越强。
    """
    if len(closes) < period * 2 + 1:
        return float("nan")
    h = _tail(highs, period * 2 + 1)
    low = _tail(lows, period * 2 + 1)
    c = _tail(closes, period * 2 + 1)

    # 计算 TR、+DM、-DM（从第 1 根开始，需 prev_close）
    trs: list[float] = []
    plus_dms: list[float] = []
    minus_dms: list[float] = []
    for i in range(1, len(c)):
        pc = c[i - 1]
        ph = h[i - 1]
        pl = low[i - 1]
        tr = max(h[i] - low[i], abs(h[i] - pc), abs(low[i] - pc))
        up_move = h[i] - ph
        down_move = pl - low[i]
        plus_dm = up_move if up_move > down_move and up_move > 0 else 0.0
        minus_dm = down_move if down_move > up_move and down_move > 0 else 0.0
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    # Wilder 平滑：首值为前 period 个值之和，后续 smoothed = (prev*(period-1) + cur) / period
    def wilder_smooth(values: list[float]) -> list[float]:
        if len(values) < period:
            return []
        first = sum(values[:period])
        smoothed = [first]
        for i in range(period, len(values)):
            smoothed.append((smoothed[-1] * (period - 1) + values[i]) / period)
        return smoothed

    smooth_tr = wilder_smooth(trs)
    smooth_plus = wilder_smooth(plus_dms)
    smooth_minus = wilder_smooth(minus_dms)

    # 计算 DX 序列
    dxs: list[float] = []
    for i in range(len(smooth_tr)):
        tr = smooth_tr[i]
        if tr == 0:
            dxs.append(0.0)
            continue
        plus_di = 100.0 * smooth_plus[i] / tr
        minus_di = 100.0 * smooth_minus[i] / tr
        di_sum = plus_di + minus_di
        if di_sum == 0:
            dxs.append(0.0)
        else:
            dxs.append(100.0 * abs(plus_di - minus_di) / di_sum)

    # ADX = 对 DX 做 Wilder 平滑，取最后一个值
    # Wilder 原始方法：首个 ADX 为前 period 个 DX 的平均值，非总和
    if len(dxs) < period:
        return float("nan")
    adx_first = sum(dxs[:period]) / period
    adx_vals = [adx_first]
    for i in range(period, len(dxs)):
        adx_vals.append((adx_vals[-1] * (period - 1) + dxs[i]) / period)
    return adx_vals[-1]


def sar_last(
    highs: Sequence[float], lows: Sequence[float], acceleration: float = 0.02, maximum: float = 0.2
) -> float:
    """抛物线转向指标 SAR（Wilder 状态机）。

    状态机维护 trend(1=多头,-1=空头)、EP(极值点)、AF(加速因子)：
        SAR[i] = SAR[i-1] + AF * (EP - SAR[i-1])
    若价格穿越 SAR，则趋势反转：SAR 重置为 EP，AF 复位，方向翻转。

    防未来函数：第 i 根的 SAR 仅依赖第 i 根及之前的 high/low，不回看未来。
    数据不足（len < 2）时返回 float("nan")。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        acceleration: 初始加速因子，默认 0.02
        maximum: 最大加速因子，默认 0.2

    返回:
        float —— 最后一根 bar 的 SAR 值。
    """
    if len(highs) == 0 or len(lows) == 0:
        return float("nan")
    n = len(highs)
    if n < 2:
        return float("nan")
    h = _tail(highs, n)
    low = _tail(lows, n)

    # 初始趋势判断：若第 2 根高价 >= 第 1 根高价，判定为多头趋势
    trend = 1 if h[1] >= h[0] else -1
    ep = low[0] if trend > 0 else h[0]
    prev = low[0] if trend > 0 else h[0]  # 等价 SAR[0]
    af = acceleration

    for i in range(1, n):
        cur = prev + af * (ep - prev)
        hi = h[i]
        lo = low[i]
        if trend > 0:
            if lo < cur:
                # 趋势反转：多头转空头
                trend = -1
                cur = ep
                ep = lo
                af = acceleration
            else:
                if hi > ep:
                    ep = hi
                    nxt_af = af + acceleration
                    af = nxt_af if nxt_af <= maximum else maximum
        else:
            if hi > cur:
                # 趋势反转：空头转多头
                trend = 1
                cur = ep
                ep = hi
                af = acceleration
            else:
                if lo < ep:
                    ep = lo
                    nxt_af = af + acceleration
                    af = nxt_af if nxt_af <= maximum else maximum
        prev = cur
    return prev


def obv_last(closes: Sequence[float], volumes: Sequence[float]) -> float:
    """能量潮指标 OBV（On Balance Volume）的最后值。

    计算规则：
        close[i] > close[i-1]：OBV[i] = OBV[i-1] + volume[i]
        close[i] < close[i-1]：OBV[i] = OBV[i-1] - volume[i]
        close[i] == close[i-1]：OBV[i] = OBV[i-1]
    初始 OBV[0] = volume[0]。

    防未来函数：第 i 根仅依赖 close[i]、close[i-1] 及 volume[i]，不回看未来。

    参数:
        closes: 收盘价序列（时间递增）
        volumes: 成交量序列（时间递增）

    返回:
        float —— 最后一根 bar 的 OBV 值；序列为空时返回 0.0。
    """
    if len(closes) == 0 or len(volumes) == 0:
        return 0.0
    n = min(len(closes), len(volumes))
    obv = volumes[0]
    for i in range(1, n):
        if closes[i] > closes[i - 1]:
            obv += volumes[i]
        elif closes[i] < closes[i - 1]:
            obv -= volumes[i]
    return obv


def vwap_last(
    highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], volumes: Sequence[float]
) -> float:
    """成交量加权平均价 VWAP（Volume Weighted Average Price）的最后值。

    计算公式：VWAP = sum(typical_price * volume) / sum(volume)
    其中 typical_price = (high + low + close) / 3，窗口为全部传入序列。

    防未来函数：仅使用传入的历史序列（尾部窗口），不回看未来。
    若成交量总和为 0 或序列为空，返回 float("nan")。

    参数:
        highs: 最高价序列（时间递增）
        lows: 最低价序列（时间递增）
        closes: 收盘价序列（时间递增）
        volumes: 成交量序列（时间递增）

    返回:
        float —— 最后一根 bar 的 VWAP 值。
    """
    n = min(len(highs), len(lows), len(closes), len(volumes))
    if n == 0:
        return float("nan")
    tp_sum = 0.0
    vol_sum = 0.0
    for i in range(n):
        tp = (highs[i] + lows[i] + closes[i]) / 3.0
        tp_sum += tp * volumes[i]
        vol_sum += volumes[i]
    if vol_sum == 0:
        return float("nan")
    return tp_sum / vol_sum
