"""策略单元测试。

遵循 PEP8 规范，测试 on_bar 信号产生与风控校验。
"""

from __future__ import annotations

import pytest

from futures_quant.strategy.base import StrategyBase
from futures_quant.strategy.cta.dual_thrust import DualThrust
from futures_quant.strategy.cta.vortex import Vortix
from futures_quant.strategy.cta.ichimoku import Ichimoku
from futures_quant.strategy.cta.trailing_atr import TrailingATR
from futures_quant.strategy.cta.keltner import Keltner
from futures_quant.core.types import Direction, Offset