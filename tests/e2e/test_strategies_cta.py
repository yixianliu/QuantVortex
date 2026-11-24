"""M4.1 CTA 策略验收（事件驱动 API 版）。

背景：旧用例基于已删除的向量化 generate_signals(df) API，内核演进后
策略统一为 on_bar(bar) + 引擎下单。本验收改为「真实 Backtester 端到端」：
对 5 个 CTA 策略分别跑一次确定性合成行情回测，断言：
    - 回测可正常完成（不再出现标量/数组误用导致的运行时崩溃）；
    - 趋势性行情下能产生成交（验证开仓信号真实可达）。

数据固定随机种子，保证跨机器可复现。
历史表现不代表未来，不构成任何投资建议，期货交易有杠杆风险。
"""
from __future__ import annotations

import os
import sys

_PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJ_ROOT not in sys.path:
    sys.path.insert(0, _PROJ_ROOT)

import numpy as np
import pandas as pd

from futures_quant.backtest.backtester import Backtester
from futures_quant.config.settings import Config
from futures_quant.data.contract_specs import build_contract
from futures_quant.strategy.cta.dual_thrust import DualThrust
from futures_quant.strategy.cta.ichimoku import Ichimoku
from futures_quant.strategy.cta.keltner import Keltner
from futures_quant.strategy.cta.trailing_atr import TrailingATR
from futures_quant.strategy.cta.vortex import Vortix

_SYMBOL = "rb.SHFE"
_N = 120  # 样本根数：覆盖各策略最大窗口（Ichimoku senkou_b=52）+ 充足突破机会


class _CtaFeed:
    """确定性合成行情源：30 根震荡 + 50 根上行 + 40 根回调，含跳空缺口。

    缺口 bar（第 35/55 根向上跳空、第 75/95 根向下跳空）用于满足
    DualThrust / TrailingATR 的「前收 + k×阈值」突破条件——
    这两个策略对平滑趋势不敏感，需要单日大幅跳空才能触发开仓，
    与真实期货行情（隔夜消息缺口）的形态一致。
    实现 Backtester 所需的最小 feed 协议 get_history。
    """

    # 缺口位置与幅度：(bar 序号, 跳空点数)
    _GAPS = [(35, 60.0), (55, 70.0), (75, -70.0), (95, -60.0)]

    def get_history(self, symbol, start, end, period):
        """返回带趋势段与缺口 bar 的日线 DataFrame（固定种子，可复现）。"""
        rng = np.random.default_rng(42)
        dates = pd.date_range(start="2026-01-01", periods=_N, freq="D")
        price = 4000.0
        closes: list[float] = []
        gap_map = dict(self._GAPS)
        for i in range(_N):
            if i < 30:
                step = rng.normal(0.0, 2.0)      # 震荡期：建立指标窗口
            elif i < 80:
                step = rng.normal(3.0, 1.5)      # 上行趋势期
            else:
                step = rng.normal(-2.5, 1.5)     # 回调期：触发平仓/反向信号
            price = max(price + float(step) + gap_map.get(i, 0.0), 100.0)
            closes.append(price)
        closes_arr = np.asarray(closes)
        return pd.DataFrame({
            "datetime": dates,
            "open": closes_arr,
            "high": closes_arr + 5.0,
            "low": closes_arr - 5.0,
            "close": closes_arr,
            "volume": 1000,
            "open_interest": 50000,
        })


def _run_cta(strategy_cls) -> dict:
    """用真实 Backtester 对单个策略跑一次端到端回测，返回指标字典。"""
    cfg = Config()
    bt = Backtester(cfg, _CtaFeed())
    bt.add_contract(build_contract(_SYMBOL))
    bt.add_strategy(strategy_cls(symbol=_SYMBOL))
    res = bt.run(symbol=_SYMBOL, start="2026-01-01", end="2026-12-31",
                 period="D", warmup=0)
    return dict(res.get("metrics") or {})


def _assert_cta_end_to_end(strategy_cls) -> None:
    """CTA 策略端到端验收：回测完成且趋势行情下至少 1 笔成交。"""
    metrics = _run_cta(strategy_cls)
    fills = int(metrics.get("num_fills") or 0)
    assert fills >= 1, (
        f"{strategy_cls.__name__}: 趋势行情下应至少产生 1 笔成交"
        f"（验证开仓信号可达），实际指标={metrics}"
    )


def test_dual_thrust():
    """DualThrust 双线突破端到端回测。"""
    _assert_cta_end_to_end(DualThrust)


def test_keltner():
    """Keltner 通道端到端回测。"""
    _assert_cta_end_to_end(Keltner)


def test_ichimoku():
    """Ichimoku 一目均衡表端到端回测。"""
    _assert_cta_end_to_end(Ichimoku)


def test_vortix():
    """Vortix 端到端回测。"""
    _assert_cta_end_to_end(Vortix)


def test_trailing_atr():
    """TrailingATR 跟踪止损端到端回测。"""
    _assert_cta_end_to_end(TrailingATR)


if __name__ == "__main__":
    test_dual_thrust()
    test_keltner()
    test_ichimoku()
    test_vortix()
    test_trailing_atr()
    print("test_strategies_cta.py 全绿")
