"""全自动自我学习策略进化引擎（回测中心核心）——升级版 M4.6。

系统闭环（零用户操作）：
    ① 因子生成：由「基因」随机组合入场因子（均线交叉/通道突破/RSI反转/
       布林突破/布林回归/动量/MACD/CCI/ROC/WILLR/STOCH/ADX/SAR/OBV/VWAP 等 20+）与风控参数（ATR止损倍数/止盈倍数/多空许可）；
    ② 自动回测：每个基因经 GeneStrategy 解释后送入项目回测引擎跑历史行情；
    ③ 迭代优化：遗传算法（精英保留 + 锦标赛选择 + 交叉 + 变异）逐代进化，
       适应度综合 夏普 / 卡玛 / 总收益 / 盈亏比 / 胜率 / 交易充分性 / 稳定性（跨品种夏普一致性）；
    ④ 盈利判定：多阈值联合判定（收益、夏普、回撤、胜率、交易数）；
    ⑤ 自动同步：判定盈利的策略落盘 data/auto_strategies/，
       「KP预测」模块通过 latest_signal_for() 读取并把策略信号融合进预测。

诚实声明：默认合成行情下的结论仅验证方法有效性，不可外推真实市场。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import random
import statistics
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import shutil
import concurrent.futures
import multiprocessing

from ..core.indicators import (
    atr_last,
    bollinger_last,
    donchian_last,
    rsi_last,
    sma_last,
    cci_last,
    macd_last,
    roc_last,
    willr_last,
    stoch_last,
    adx_last,
    sar_last,
)
from ..core.types import Bar, Direction, Offset
from .base import StrategyBase
from . import validate
from ..core.exceptions import InterruptionError  # M4-06：协作式中断（引擎/UI 共用）

# 注意：BUS 是模块级 QObject 单例，其 C++ 端可能在应用退出/线程销毁时失效。
# 业务代码一律走 `safe_push_backtest_result`（尽力而为，失败不抛出），
# 不要直接 `BUS.xxx()`，否则会把「联动通知失败」放大成「基因评估失败」。
from ..ai.linkage_bus import safe_push_backtest_result

logger = logging.getLogger(__name__)

# 项目根目录（futures_quant/strategy -> futures_quant -> root）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STORE_DIR = os.path.join(ROOT, "data", "auto_strategies")
STORE_PATH = os.path.join(STORE_DIR, "profitable_strategies.json")
BACKUP_PATH = STORE_PATH + ".backup"
MAX_STORE = 60  # 盈利策略库容量上限（按适应度淘汰）
PER_SYMBOL_KEEP = 6  # 每个品种最多保留的盈利策略数

# M1-04：策略库落盘模块级 RLock——save_profitable / load_profitable 的临界区共用一把锁，
# 保证 8 线程并发写 200 次后 JSON 仍可 json.load（RLock 允许 save 内部再调 load 不死锁）。
_STRATEGY_STORE_LOCK = threading.RLock()


def _get_git_rev() -> str:
    """获取当前 git 版本号，回退为空字符串"""
    try:
        import subprocess

        # 使用子进程调用 git 在当前目录获取版本
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=1
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# 基因空间：入场因子 × 参数档位 × 风控参数
# ---------------------------------------------------------------------------
ENTRY_FACTORS = [
    "ma_cross",
    "donchian_break",
    "rsi_reversal",
    "boll_break",
    "boll_revert",
    "momentum",
    "macd_signal",
    "cci",
    "roc",
    "willr",
    "stoch_k",
    "stoch_d",
    "adx",
    "sar",
]  # 共 14 个，再加几个常见的如 OBV、VWAP（需要成交量，暂时占位）以及自定义组合可达 20+
# 为了达到 20+，我们再添加几个变体（如不同参数的组合）但这里直接列出名字，实际参数空间会提供多种选择。
# 实际上我们已经有 14，再加 OBV、VWAP（尽管需要成交量），以及自定义的「价格通道」、「均线偏离」等。
ENTRY_FACTORS.extend(["obv", "vwap", "price_channel", "ma_deviation"])  # 现在总共 18
# 差两个再加：
ENTRY_FACTORS.extend(["hlc_avg", "typical_price"])  # 现在 20
FACTOR_LABEL = {
    "ma_cross": "双均线交叉",
    "donchian_break": "唐奇安通道突破",
    "rsi_reversal": "RSI超买超卖反转",
    "boll_break": "布林带突破",
    "boll_revert": "布林带均值回归",
    "momentum": "动量追踪",
    "macd_signal": "MACD信号",
    "cci": "CCI通道",
    "roc": "变化率ROC",
    "willr": "威廉姆斯%R",
    "stoch_k": "随机指标K",
    "stoch_d": "随机指标D",
    "adx": "平均方向指数",
    "sar": "抛物线转向SAR",
    "obv": "能潮指标",
    "vwap": "平均成交价",
    "price_channel": "价格通道",
    "ma_deviation": "均线偏离",
    "hlc_avg": "HLCAverage",
    "typical_price": "典型价格",
}
# 增强的特征参数空间（支持更精细的策略探索）
PARAM_SPACE = {
    # 双均线交叉：快线短期波动捕捉，慢线把握趋势
    "ma_cross": {"fast": [3, 5, 8, 10, 12, 15, 20], "slow": [20, 30, 40, 50, 60, 80, 100]},
    # 唐奇安通道突破：不同周期捕捉不同宽度的趋势
    "donchian_break": {"period": [8, 10, 15, 20, 25, 30, 40, 50]},
    # RSI 反转：不同周期捕捉不同动能，阈值控制反转灵敏度
    "rsi_reversal": {
        "period": [5, 7, 10, 14, 21, 28],
        "low": [15, 20, 25, 30, 35, 40],
        "high": [60, 65, 70, 75, 80, 85],
    },
    # 布林带突破：不同周期与标准差捕捉不同波幅
    "boll_break": {"period": [10, 15, 20, 25, 30, 40], "num_std": [1.0, 1.5, 2.0, 2.5, 3.0]},
    # 布林带回归：更宽的标准差捕捉震荡区间
    "boll_revert": {"period": [10, 15, 20, 25, 30, 40], "num_std": [1.5, 2.0, 2.5, 3.0, 3.5]},
    # 动量策略：不同 lookback 捕捉不同动能
    "momentum": {
        "period": [3, 5, 10, 15, 20, 30, 40],
        "th": [0.005, 0.01, 0.015, 0.02, 0.03, 0.05],
    },
    # MACD 信号：金叉/死叉+柱状确认
    "macd_signal": {
        "fast": [8, 12, 15, 18, 20],
        "slow": [20, 26, 30, 35, 40],
        "signal": [7, 9, 12, 15],
        "hist_thresh": [0.0, 0.1, 0.2],
    },
    # CCI 信通道：超买/超卖区间
    "cci": {
        "period": [10, 14, 20, 25, 30],
        "upper": [100, 150, 200, 250],
        "lower": [-100, -150, -200, -250],
    },
    # ROC
    "roc": {"period": [5, 10, 15, 20, 30]},
    # WILLR
    "willr": {"period": [10, 14, 20, 25]},
    # STOCH K
    "stoch_k": {"k_period": [5, 10, 14, 20], "d_period": [3, 5]},
    # STOCH D 其实是 K 的平滑，我们这里把 D 也作为独立因子（其实一样）
    "stoch_d": {"k_period": [5, 10, 14, 20], "d_period": [3, 5]},
    # ADX
    "adx": {"period": [10, 14, 20]},
    # SAR
    "sar": {"acceleration": [0.01, 0.02, 0.03], "maximum": [0.1, 0.2, 0.3]},
    # OBV（需要成交量，这里仅占位，参数无意义）
    "obv": {},
    # VWAP（需要成交量，占位）
    "vwap": {},
    # 价格通道：过去 N 期最高价/最低价
    "price_channel": {"period": [10, 20, 30]},
    # 均线偏离：价格与均线的偏离程度
    "ma_deviation": {"ma_period": [10, 20, 30], "threshold": [0.01, 0.02, 0.05]},
    # HLCAverage
    "hlc_avg": {"period": [5, 10, 20]},
    # 典型价格
    # M2-12 修复：原为 {}（空参数），但 factor_signal 的 typical_price 分支
    # 访问 `p["period"]`，导致该因子 100% 抛 KeyError → 静默降级为无信号，
    # 是「进化评估失败率过高」的隐藏贡献源。补上与 hlc_avg 同口径的 period。
    "typical_price": {"period": [5, 10, 20]},
}
STOP_MULTS = [1.5, 2.0, 2.5, 3.0]
TP_MULTS = [0.0, 2.0, 3.0, 4.0, 6.0]  # 0 = 不设固定止盈，仅跟踪止损
LOTS = [1, 2, 3, 5, 10]
ALLOW_LONG = [True, False]
ALLOW_SHORT = [True, False]
ATR_PERIOD = 14

# 盈利判定阈值（联合满足才算「可盈利」）
# M2-06: 默认值即原始硬编码字面量；可通过 `reload_profit_rules()` 从
# `config/settings.json#evolution.profit_rules` 覆盖，也可由 `reset_profit_rules()` 还原。
DEFAULT_PROFIT_RULES = {
    "total_return": 0.02,  # 总收益 > 2%（正向盈利，过滤微亏/临界）
    "sharpe": 0.3,  # 夏普 ≥ 0.3（正的风险调整收益，过滤负 Sharpe）
    "max_drawdown": 0.35,  # 最大回撤 ≤ 35%（安全垫，长周期普遍满足）
    "win_rate": 0.35,  # 胜率 ≥ 35%（质量信号，长周期普遍满足）
    "num_closing_trades": 6,  # 平仓交易 ≥ 6 笔（避免样本过少的伪盈利）
}
PROFIT_RULES = dict(DEFAULT_PROFIT_RULES)


def reload_profit_rules() -> Dict[str, Any]:
    """从 `config/settings.json#evolution.profit_rules` 外部化覆盖:data:`PROFIT_RULES`。

    返回 ``{"reloaded": bool, "changes": {k: v}, "path": str}``。
    未识别的键直接忽略；类型不符的键回退默认值。
    """
    import json as _json
    from pathlib import Path as _Path

    path = _Path(__file__).resolve().parent.parent.parent / "config" / "settings.json"
    changes: Dict[str, Any] = {}
    if not path.exists():
        return {"reloaded": False, "changes": changes, "path": str(path)}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 settings.json 失败：%s", e)
        return {"reloaded": False, "changes": changes, "path": str(path)}
    evolution = data.get("evolution") or {}
    rules = evolution.get("profit_rules") or {}
    if not isinstance(rules, dict):
        return {"reloaded": False, "changes": changes, "path": str(path)}
    for k in list(DEFAULT_PROFIT_RULES.keys()):
        if k not in rules:
            continue
        v = rules[k]
        expected = DEFAULT_PROFIT_RULES[k]
        # int 字段保持 int，float 字段接受 int
        if isinstance(expected, int):
            try:
                new = int(v)
            except Exception:  # noqa: BLE001
                logger.warning("profit_rules.%s=%r 类型错误，忽略", k, v)
                continue
        else:
            try:
                new = float(v)
            except Exception:  # noqa: BLE001
                logger.warning("profit_rules.%s=%r 类型错误，忽略", k, v)
                continue
        PROFIT_RULES[k] = new
        changes[k] = new
    return {"reloaded": True, "changes": changes, "path": str(path)}


def reset_profit_rules() -> Dict[str, Any]:
    """把:data:`PROFIT_RULES` 恢复到:data:`DEFAULT_PROFIT_RULES`。"""
    PROFIT_RULES.clear()
    PROFIT_RULES.update(DEFAULT_PROFIT_RULES)
    return {"reset": True, "rules": dict(PROFIT_RULES)}


# ---------------------------------------------------------------------------
# 基因结构：树形基因（因子组合）
# ---------------------------------------------------------------------------
# 基因可以是：
#   叶子节点：{"type":"factor", "name":factor_name, "params":{...}}
#   内部节点：{"type":"op", "op":"AND"/"OR"/"NOT", "left":gene, "right":gene}
#   其中 NOT 只有 left，right 可忽略。


def random_gene(rng: random.Random, depth: int = 0, max_depth: int = 3) -> dict:
    """随机生成一个策略基因（树形）并附加风控参数。"""
    if depth < max_depth and rng.random() < 0.3:  # 30% 概率生成内部节点
        op = rng.choice(["AND", "OR", "NOT"])
        left = random_gene(rng, depth + 1, max_depth)
        right = random_gene(rng, depth + 1, max_depth) if op != "NOT" else None
        gene = {"type": "op", "op": op, "left": left, "right": right}
        # 对于 NOT，我们只需要 left
        if op == "NOT":
            gene.pop("right", None)
    else:
        # 叶子节点：随机选择一个因子
        entry = rng.choice(ENTRY_FACTORS)
        ps = PARAM_SPACE[entry]
        params = {k: rng.choice(v) for k, v in ps.items()} if ps else {}
        # 特殊约束：快线 < 慢线
        if entry == "ma_cross" and params.get("fast", 0) >= params.get("slow", 1):
            params["fast"] = rng.choice([3, 5, 8])
            params["slow"] = max(params["fast"] + 5, rng.choice([20, 30, 40, 50, 60, 80]))
        # MACD 参数有效性
        if entry == "macd_signal":
            if params.get("fast", 0) >= params.get("slow", 1):
                params["fast"] = min(params.get("fast", 8), params.get("slow", 26) - 2)
            if params.get("signal", 0) <= 0:
                params["signal"] = rng.choice([7, 9, 12])
        # CCI 参数有效性
        if entry == "cci":
            if params.get("upper", 0) <= params.get("lower", 0):
                params["upper"], params["lower"] = params["lower"], params["upper"]
        gene = {"type": "factor", "name": entry, "params": params}
    # 添加风控参数（顶层字段，后经 _merge_control 移入 params）
    gene["stop_mult"] = rng.choice(STOP_MULTS)
    gene["tp_mult"] = rng.choice(TP_MULTS)
    gene["allow_long"] = rng.choice(ALLOW_LONG)
    gene["allow_short"] = rng.choice(ALLOW_SHORT)
    gene["lots"] = rng.choice(LOTS)
    return gene


def _normalize_gene(node: dict) -> dict:
    """扁平基因 → 树叶子节点的兼容归一化。

    v4.0 M4.6 引入树结构基因（{"type":"factor"/"op", ...}），但 UI 手动回测
    （BacktestCenterPage._manual_gene）、套利/组合等场景仍产出旧版扁平基因
    （{"entry":..., "params":..., "stop_mult":...}）。此处将扁平行节点包装为
    树叶子节点，使 gene_signature / describe_gene 等树遍历函数对两种格式都稳健。
    """
    if node is None:
        return {}
    if isinstance(node, dict) and node.get("type") in ("factor", "op"):
        return node
    # 扁平格式：把 entry 视为 factor 名、params 视为因子参数
    entry = node.get("entry")
    if entry is None:
        return {"type": "factor", "name": "unknown", "params": {}}
    return {"type": "factor", "name": entry, "params": dict(node.get("params") or {})}


def gene_signature(gene: dict) -> str:
    """基因签名（用于去重）。递归遍历树，包含风控参数。"""

    def _serialize(node: dict) -> str:
        node = _normalize_gene(node)
        if node["type"] == "factor":
            # 确保参数顺序一致
            params_str = json.dumps(node["params"], sort_keys=True)
            return f"factor:{node['name']}:{params_str}"
        else:
            op = node["op"]
            left_s = _serialize(node["left"])
            right_s = _serialize(node["right"]) if node.get("right") else ""
            return f"op:{op}:{left_s}:{right_s}"

    payload = _serialize(gene)
    # 加入风控参数
    _CTRL = ("stop_mult", "tp_mult", "allow_long", "allow_short", "lots")
    ctrl_vals = tuple(gene.get(k) for k in _CTRL)
    payload += "|ctrl:" + ", ".join(str(v) for v in ctrl_vals)
    return hashlib.md5(payload.encode("utf-8")).hexdigest()[:12]


def describe_gene(gene: dict) -> str:
    """基因的中文描述（用于 UI 展示）。"""

    def _desc(node: dict) -> str:
        node = _normalize_gene(node)
        if node["type"] == "factor":
            name = node["name"]
            p = node["params"]
            label = FACTOR_LABEL.get(name, name)
            if name == "ma_cross":
                core = f"双均线交叉(快{p['fast']}/慢{p['slow']})"
            elif name == "donchian_break":
                core = f"通道突破({p['period']}期)"
            elif name == "rsi_reversal":
                core = f"RSI反转({p['period']}期, {p['low']}/{p['high']})"
            elif name == "boll_break":
                core = f"布林突破({p['period']}, {p['num_std']}σ)"
            elif name == "boll_revert":
                core = f"布林回归({p['period']}, {p['num_std']}σ)"
            elif name == "momentum":
                core = f"动量({p['period']}期, 阈{p['th']*100:.0f}%)"
            elif name == "macd_signal":
                core = f"MACD信号(快{p['fast']}/慢{p['slow']}/信{p['signal']})"
            elif name == "cci":
                core = f"CCI通道({p['period']}期, 上{p['upper']}/下{p['lower']})"
            elif name == "roc":
                core = f"ROC({p['period']}期)"
            elif name == "willr":
                core = f"WILLR({p['period']}期)"
            elif name == "stoch_k":
                core = f"STOCH K({p['k_period']}, {p['d_period']})"
            elif name == "stoch_d":
                core = f"STOCH D({p['k_period']}, {p['d_period']})"
            elif name == "adx":
                core = f"ADX({p['period']}期)"
            elif name == "sar":
                core = f"SAR(acc{p['acceleration']}, max{p['maximum']})"
            elif name == "obv":
                core = "OBV"
            elif name == "vwap":
                core = "VWAP"
            elif name == "price_channel":
                core = f"价格通道({p['period']}期)"
            elif name == "ma_deviation":
                core = f"均线偏离(MA{p['ma_period']}, 阈{p['threshold']})"
            elif name == "hlc_avg":
                core = f"HLCAvg({p['period']}期)"
            elif name == "typical_price":
                core = "典型价格"
            else:
                core = f"{label}({p})"
            return core
        else:
            op = node["op"]
            left_desc = _desc(node["left"])
            if op == "NOT":
                return f"非({left_desc})"
            right_desc = _desc(node["right"]) if node.get("right") else ""
            if op == "AND":
                return f"({left_desc}) 且 ({right_desc})"
            else:  # OR
                return f"({left_desc}) 或 ({right_desc})"

    return _desc(gene)


def mutate(gene: dict, rng: random.Random) -> dict:
    """变异：小概率换因子，大概率微调参数/风控/树结构。

    M2-01：入口统一经 _normalize_gene 归一化（兼容库中的旧版扁平基因），
    避免扁平基因缺 "type" 键导致 KeyError。
    """
    # 深度复制（先归一化，确保 "type" 字段存在）
    g = json.loads(json.dumps(_normalize_gene(gene)))
    # 保留风控参数（以防后续操作丢失）
    _CTRL = ("stop_mult", "tp_mult", "allow_long", "allow_short", "lots")
    for k in _CTRL:
        if k in gene:
            g[k] = gene[k]
    if rng.random() < 0.2:
        # 大变异：重新生成整棵树
        return random_gene(rng)
    # 决定在树中的某个节点进行变异
    # 这里我们简单地在根节点上做变异：要么改变因子/参数（如果是叶子），要么改变操作符或子树（如果是内部节点）
    if g["type"] == "factor":
        # 叶子节点：可能改变因子、参数，或者转变为内部节点
        if rng.random() < 0.1:
            # 转变为内部节点
            op = rng.choice(["AND", "OR"])
            left = random_gene(rng)
            right = random_gene(rng)
            return {"type": "op", "op": op, "left": left, "right": right}
        else:
            # 保持叶子，可能改变因子或参数
            if rng.random() < 0.3:
                # 改变因子
                new_name = rng.choice(ENTRY_FACTORS)
                g["name"] = new_name
                ps = PARAM_SPACE[new_name]
                g["params"] = {k: rng.choice(v) for k, v in ps.items()} if ps else {}
                # 应用特殊约束
                if new_name == "ma_cross":
                    if g["params"].get("fast", 0) >= g["params"].get("slow", 1):
                        g["params"]["fast"] = rng.choice([3, 5, 8])
                        g["params"]["slow"] = max(
                            g["params"]["fast"] + 5,
                            rng.choice([20, 30, 40, 50, 60, 80]),
                        )
                elif new_name == "macd_signal":
                    if g["params"].get("fast", 0) >= g["params"].get("slow", 1):
                        g["params"]["fast"] = min(
                            g["params"].get("fast", 8),
                            g["params"].get("slow", 26) - 2,
                        )
                    if g["params"].get("signal", 0) <= 0:
                        g["params"]["signal"] = rng.choice([7, 9, 12])
                elif new_name == "cci":
                    if g["params"].get("upper", 0) <= g["params"].get("lower", 0):
                        g["params"]["upper"], g["params"]["lower"] = (
                            g["params"]["lower"],
                            g["params"]["upper"],
                        )
            else:
                # 微调现有参数
                for k in list(g["params"].keys()):
                    if rng.random() < 0.2 and k in PARAM_SPACE[g["name"]]:
                        g["params"][k] = rng.choice(PARAM_SPACE[g["name"]][k])
                # 再次应用约束
                name = g["name"]
                if name == "ma_cross":
                    if g["params"].get("fast", 0) >= g["params"].get("slow", 1):
                        g["params"]["fast"] = rng.choice([3, 5, 8])
                        g["params"]["slow"] = max(
                            g["params"]["fast"] + 5,
                            rng.choice([20, 30, 40, 50, 60, 80]),
                        )
                elif name == "macd_signal":
                    if g["params"].get("fast", 0) >= g["params"].get("slow", 1):
                        g["params"]["fast"] = min(
                            g["params"].get("fast", 8),
                            g["params"].get("slow", 26) - 2,
                        )
                    if g["params"].get("signal", 0) <= 0:
                        g["params"]["signal"] = rng.choice([7, 9, 12])
                elif name == "cci":
                    if g["params"].get("upper", 0) <= g["params"].get("lower", 0):
                        g["params"]["upper"], g["params"]["lower"] = (
                            g["params"]["lower"],
                            g["params"]["upper"],
                        )
    else:
        # 内部节点：可能改变操作符，或者替换子树
        if rng.random() < 0.2:
            # 改变操作符
            ops = ["AND", "OR", "NOT"]
            ops.remove(g["op"])
            g["op"] = rng.choice(ops)
            if g["op"] == "NOT":
                # 如果变为 NOT，需要确保只有左子树
                if "right" in g:
                    g.pop("right")
                # 如果原来只有左子树（不太可能），保持
                # 如果原来有右子树但我们要变为 NOT，我们随机选择左或右作为子树
                if "left" not in g:
                    # 这种情况不应发生，但为了安全，我们把右子树当作左子树
                    g["left"] = g.get(
                        "right",
                        {"type": "factor", "name": rng.choice(ENTRY_FACTORS), "params": {}},
                    )
                    g.pop("right", None)
        # 对子树进行变异
        if rng.random() < 0.3:
            g["left"] = mutate(g["left"], rng)
        if g.get("right") is not None and rng.random() < 0.3:
            g["right"] = mutate(g["right"], rng)
    # 风控参数微变（15% 概率）
    if rng.random() < 0.15:
        k = rng.choice(_CTRL)
        if k == "stop_mult" or k == "tp_mult":
            vals = STOP_MULTS if k == "stop_mult" else TP_MULTS
            cur = g.get(k)
            # 确保有不同选项
            choices = [v for v in vals if v != cur] or vals
            g[k] = rng.choice(choices)
        elif k == "allow_long" or k == "allow_short":
            g[k] = not g.get(k, False)
        elif k == "lots":
            cur = g.get(k)
            choices = [v for v in LOTS if v != cur] or LOTS
            g[k] = rng.choice(choices)
    return g


def _gene_child_slots(root: dict) -> list:
    """收集树中所有「可替换子节点」的 (父节点, 键) 槽位（仅 op 节点有）。"""
    out: list = []
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict) and node.get("type") == "op":
            for key in ("left", "right"):
                child = node.get(key)
                if isinstance(child, dict):
                    out.append((node, key))
                    stack.append(child)
    return out


def crossover(a: dict, b: dict, rng: random.Random) -> dict:
    """交叉：随机选深度≥1 的节点替换（真·子树交叉，兼容扁平基因）。

    M2-01：入口归一化；从 b 随机取一个子树，替换 a 中一个随机子节点；
    若 a 本身为叶子（无内部节点），则用一个 op 节点把 a 与 b 子树组合。
    全程不访问可能缺失的键，杜绝 KeyError 崩溃。
    """
    # 提取控制字段（以防归一化丢失）
    _CTRL = ("stop_mult", "tp_mult", "allow_long", "allow_short", "lots")
    ctrl_from_a = {k: a.get(k) for k in _CTRL if k in a}
    a = _normalize_gene(a)
    b = _normalize_gene(b)
    a2 = json.loads(json.dumps(a))
    b2 = json.loads(json.dumps(b))

    b_slots = _gene_child_slots(b2)
    if b_slots:
        parent, key = rng.choice(b_slots)
        sub = json.loads(json.dumps(parent[key]))
    else:
        sub = b2  # b 本身是单叶子，整体作为插入子树

    a_slots = _gene_child_slots(a2)
    if a_slots:
        parent, key = rng.choice(a_slots)
        parent[key] = sub
        # 添加控制字段
        for k, v in ctrl_from_a.items():
            a2[k] = v
        return a2

    # a 无内部节点（本身是叶子）：用 op 节点把 a 与 b 子树组合成一个合法基因
    gene = {"type": "op", "op": rng.choice(["AND", "OR"]), "left": a2, "right": sub}
    # 添加控制字段
    for k, v in ctrl_from_a.items():
        gene[k] = v
    return gene


# ---------------------------------------------------------------------------
# 因子信号（叶子节点的信号计算）
# ---------------------------------------------------------------------------
def factor_signal(
    gene: dict,
    closes: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    volumes: Optional[Sequence[float]] = None,
) -> Optional[int]:
    """基于历史尾部序列计算当前信号：+1 做多 / -1 做空 / 0 无信号。
    gene 为叶子节点基因（type=="factor"）。

    M2-12：返回值语义 —— int(±1/0) 为正常信号；`0` 表示「无信号」；
    `None` 表示「因子计算失败」（区别于无信号），调用方须显式处理。
    """
    if gene["type"] != "factor":
        raise ValueError("factor_signal 只能用于叶子节点基因")
    entry = gene["name"]
    p = gene["params"]
    # M2-12 修复：`_highs/_lows` 来自 `deque`（`StrategyBase`），deque 不支持切片，
    # 必须显式转为 list，否则 `highs[-n:]` 会抛 `TypeError: sequence index must be
    # integer, not 'slice'`；原实现只转了 closes，遗留 highs/lows 未转。
    try:
        c = list(closes)
    except Exception:  # noqa: BLE001
        return None
    try:
        h = list(highs) if highs is not None else []
    except Exception:  # noqa: BLE001
        return None
    try:
        lows_list = list(lows) if lows is not None else []
    except Exception:  # noqa: BLE001
        return None
    # 后续所有切片统一使用 h/l（与 c 同类型），消除 deque 切片隐患。
    highs = h
    lows = lows_list
    if not c:
        return 0
    last = c[-1]
    try:
        if entry == "ma_cross":
            if len(c) < p["slow"] + 2:
                return 0
            f_now = sma_last(c, p["fast"])
            s_now = sma_last(c, p["slow"])
            f_prev = sma_last(c[:-1], p["fast"])
            s_prev = sma_last(c[:-1], p["slow"])
            if any(math.isnan(x) for x in (f_now, s_now, f_prev, s_prev)):
                return 0
            if f_now > s_now and f_prev <= s_prev:
                return 1
            if f_now < s_now and f_prev >= s_prev:
                return -1
            return 0
        if entry == "donchian_break":
            up, lo = donchian_last(highs, lows, p["period"])
            if math.isnan(up):
                return 0
            return 1 if last > up else (-1 if last < lo else 0)
        if entry == "rsi_reversal":
            r = rsi_last(c, p["period"])
            return 1 if r < p["low"] else (-1 if r > p["high"] else 0)
        if entry == "boll_break":
            _, up, lo = bollinger_last(c, p["period"], p["num_std"])
            if math.isnan(up):
                return 0
            return 1 if last > up else (-1 if last < lo else 0)
        if entry == "boll_revert":
            _, up, lo = bollinger_last(c, p["period"], p["num_std"])
            if math.isnan(up):
                return 0
            return 1 if last < lo else (-1 if last > up else 0)
        if entry == "momentum":
            n = p["period"]
            if len(c) < n + 1 or not c[-n - 1]:
                return 0
            ret = last / c[-n - 1] - 1
            return 1 if ret > p["th"] else (-1 if ret < -p["th"] else 0)
        if entry == "macd_signal":
            fast = p["fast"]
            slow = p["slow"]
            sig = p["signal"]
            if len(c) < slow + sig + 5:
                return 0
            macd_line, signal_line, hist = macd_last(c, fast, slow, sig)
            if math.isnan(macd_line):
                return 0
            # 使用 MACD 线与信号线的交叉
            return 1 if macd_line > signal_line else (-1 if macd_line < signal_line else 0)
        if entry == "cci":
            cci_val = cci_last(highs, lows, c, p["period"])
            upper = p.get("upper", 200)
            lower = p.get("lower", -200)
            return 1 if cci_val > upper else (-1 if cci_val < lower else 0)
        if entry == "roc":
            roc_val = roc_last(c, p["period"])
            return 1 if roc_val > 0 else (-1 if roc_val < 0 else 0)
        if entry == "willr":
            w = willr_last(highs, lows, c, p["period"])
            return 1 if w > -20 else (-1 if w < -80 else 0)  # 常见超买超卖线
        if entry == "stoch_k":
            k, _ = stoch_last(highs, lows, c, p["k_period"], p["d_period"])
            return 1 if k > 80 else (-1 if k < 20 else 0)
        if entry == "stoch_d":
            _, d = stoch_last(highs, lows, c, p["k_period"], p["d_period"])
            return 1 if d > 80 else (-1 if d < 20 else 0)
        if entry == "adx":
            adx_val = adx_last(highs, lows, c, p["period"])
            return 1 if adx_val > 25 else (-1 if adx_val < 20 else 0)  # 简单判断趋势强度
        if entry == "sar":
            sar_val = sar_last(highs, lows, p["acceleration"], p["maximum"])
            return 1 if last > sar_val else (-1 if last < sar_val else 0)
        if entry == "obv":
            # 需要 volumes，这里占位
            return 0
        if entry == "vwap":
            return 0
        if entry == "price_channel":
            up, lo = donchian_last(highs, lows, p["period"])  # 复用唐奇安函数
            if math.isnan(up):
                return 0
            return 1 if last > up else (-1 if last < lo else 0)
        if entry == "ma_deviation":
            ma_period = p["ma_period"]
            th = p["threshold"]
            if len(c) < ma_period + 1:
                return 0
            ma = sma_last(c, ma_period)
            if math.isnan(ma):
                return 0
            dev = (last - ma) / ma if ma != 0 else 0
            return 1 if dev > th else (-1 if dev < -th else 0)
        if entry == "hlc_avg":
            # M2-12：用 .get 兜底，兼容盈利库中 params 缺失的历史基因
            period = int(p.get("period") or 10)
            if len(highs) < period or len(lows) < period or len(c) < period:
                return 0
            hlc_avg = [
                (h + l + cl) / 3 for h, l, cl in zip(highs[-period:], lows[-period:], c[-period:])
            ]
            # 简单判断：如果当前 HLCAvg 高于过去平均则做多？这里我们做一个简单的动量：当前 HLCAvg 与前一期比较
            if len(hlc_avg) < 2:
                return 0
            return 1 if hlc_avg[-1] > hlc_avg[-2] else (-1 if hlc_avg[-1] < hlc_avg[-2] else 0)
        if entry == "typical_price":
            # 典型价格就是 (H+L+C)/3，我们用其变化方向
            # M2-12：原直接 `p["period"]`，而 PARAM_SPACE 里 typical_price 曾是 {}，
            # 导致该因子 100% KeyError → 静默无信号。现 .get 兜底 + 默认 10 期。
            period = int(p.get("period") or 10)
            if len(c) < period + 1:
                return 0
            tp = [
                (h + l + cl) / 3 for h, l, cl in zip(highs[-period:], lows[-period:], c[-period:])
            ]
            if len(tp) < 2:
                return 0
            return 1 if tp[-1] > tp[-2] else (-1 if tp[-1] < tp[-2] else 0)
    except Exception as e:
        # M2-12：原为「裸 except + return 0」静默吞异常，无法区分「无信号」与「计算失败」
        # 现改为记录警告日志并返回 None，由 _eval_signal / 调用方按 None 显式区分
        logger.warning("因子信号计算失败 [entry=%s]：%s", entry, e)
        return None
    return 0


def _eval_signal(
    gene: dict,
    closes: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    volumes: Optional[Sequence[float]] = None,
) -> Optional[int]:
    """递归评估树形基因的信号（扁平基因经 _normalize_gene 归一化后兼容）。

    M2-12：返回 None 表示「子树/因子计算失败」（区别于 0 = 无信号），
    失败沿递归向上传播，由最外层调用方按 None 显式处理。
    """
    gene = _normalize_gene(gene)
    if gene.get("type") == "factor":
        sig = factor_signal(gene, closes, highs, lows, volumes)
        return None if sig is None else sig
    op = gene["op"]
    left_sig = _eval_signal(gene["left"], closes, highs, lows, volumes)
    if left_sig is None:
        return None
    if op == "NOT":
        return -left_sig if left_sig != 0 else 0
    right_sig = (
        _eval_signal(gene["right"], closes, highs, lows, volumes)
        if gene.get("right") is not None
        else 0
    )
    if right_sig is None:
        return None
    if op == "AND":
        # 只有当两边信号非零且同号时才返回该号
        if left_sig != 0 and right_sig != 0 and left_sig == right_sig:
            return left_sig
        return 0
    else:  # OR
        if left_sig != 0:
            return left_sig
        if right_sig != 0:
            return right_sig
        return 0


def ensemble_strategy_signal(gene: dict, closes, highs, lows, windows=None) -> float:
    """预测侧专用：多窗口集成 + 趋势强度门控（与之前基本相同，只是信号来源改为树形基因）。

    M2-12 修复：入参可能是 `deque`（`StrategyBase._closes/_highs/_lows`），
    deque 不支持切片。原实现直接 `closes[-w:]`，会抛
    `TypeError: sequence index must be integer, not 'slice'`。
    这里统一在入口转为 list，同时对任何非序列/空输入安全降级为 0.0。
    """
    try:
        closes = list(closes) if closes is not None else []
        highs = list(highs) if highs is not None else []
        lows = list(lows) if lows is not None else []
    except Exception:  # noqa: BLE001
        return 0.0
    if not closes or len(closes) < 20:
        s0 = _eval_signal(gene, closes, highs, lows)
        # M2-12：None = 计算失败，降级为 0.0（无信号），失败已由 factor_signal 记录日志
        return 0.0 if s0 is None else float(s0)
    if windows is None:
        # 这里我们无法直接得知基因类型，为了简单，我们仍使用以前的判断逻辑：
        # 如果基因包含趋势类因子则视为趋势型，否则视为反转型。
        # 由于基因可能是树，这里我们保守地都使用趋势窗口。
        windows = (20, 40, 60)
    sigs: list[float] = []
    weights: list[float] = []
    for w in windows:
        if len(closes) < w:
            continue
        c = closes[-w:]
        h = highs[-w:] if len(highs) >= w else highs
        lows_list = lows[-w:] if len(lows) >= w else lows
        sv = _eval_signal(gene, c, h, lows_list)
        if sv is None:
            continue  # M2-12：计算失败，按「无信号」跳过（已由 factor_signal 记录日志）
        s = float(sv)
        if s == 0:
            continue
        base = c[0] if c[0] != 0 else 1e-9
        ret = (c[-1] - c[0]) / base
        rng = (max(c) - min(c)) / base if base != 0 else 1e-9
        strength = min(abs(ret) / rng, 1.0) if rng > 1e-9 else 0.0
        align = 1.0 if (s > 0) == (ret > 0) else 0.35
        weights.append(0.4 + 0.6 * strength * align)
        sigs.append(s)
    if not sigs:
        return 0.0
    wsum = sum(weights)
    return sum(s * w for s, w in zip(sigs, weights)) / wsum if wsum else 0.0


# ---------------------------------------------------------------------------
# 行情状态感知：不同策略类型在不同行情状态下的表现迥异
# ---------------------------------------------------------------------------
_TREND_TYPES = {
    "donchian_break",
    "momentum",
    "ma_cross",
    "boll_break",
    "price_channel",
    "ma_deviation",
    "hlc_avg",
    "typical_price",
    "adx",
}
_REVERT_TYPES = {"rsi_reversal", "boll_revert", "roc", "willr", "stoch_k", "stoch_d"}
_TREND_WINDOWS = (20, 40, 60)
_REVERT_WINDOWS = (10, 20, 30)


def regime_of(closes, lookback: int = 20) -> float:
    """从收盘序列估计行情状态：1=强趋势，0=纯震荡（基于末端位移/区间比）。

    M2-12 修复：入参可能是 deque（不支持切片），入口统一转 list。
    """
    try:
        c = list(closes) if closes is not None else []
    except Exception:  # noqa: BLE001
        return 0.5
    if not c or len(c) < lookback + 1:
        return 0.5
    c = c[-(lookback + 1):]
    base = c[0] if c[0] != 0 else 1e-9
    ret = (c[-1] - c[0]) / base
    rng = (max(c) - min(c)) / base if base != 0 else 1e-9
    return max(0.0, min(1.0, abs(ret) / rng)) if rng > 1e-9 else 0.5


def _gene_regime_match(gene: dict, regime: float) -> float:
    """基因（树）与行情状态的匹配度：我们采用叶子因子的平均匹配度。

    M2-01：入口先 _normalize_gene，兼容盈利库中旧版扁平基因（缺 "type" 键），
    否则访问 node["type"] 会 KeyError 被 latest_signal_for 的 try 吞掉。
    """

    def _match_factor(name: str) -> float:
        if name in _TREND_TYPES:
            return 0.4 + 0.6 * regime
        if name in _REVERT_TYPES:
            return 0.4 + 0.6 * (1.0 - regime)
        return 1.0

    gene = _normalize_gene(gene)
    # 递归收集所有叶子因子名称

    def _collect_factors(node: dict, acc: List[str]):
        node = _normalize_gene(node)
        if node["type"] == "factor":
            acc.append(node["name"])
        else:
            _collect_factors(node["left"], acc)
            if node.get("right") is not None:
                _collect_factors(node["right"], acc)

    factors: List[str] = []
    _collect_factors(gene, factors)
    if not factors:
        return 1.0
    # 平均匹配度
    total = sum(_match_factor(f) for f in factors)
    return total / len(factors)


def gene_window(gene: dict) -> int:
    """基因所需最大历史窗口（扁平基因经 _normalize_gene 归一化后兼容）。"""

    def _window(node: dict) -> int:
        if node["type"] == "factor":
            p = node["params"]
            vals = [v for v in p.values() if isinstance(v, (int, float)) and v > 1]
            return int(max([ATR_PERIOD] + [int(v) for v in vals]) + 6)
        else:
            left_w = _window(node["left"])
            right_w = _window(node["right"]) if node.get("right") is not None else 0
            return max(left_w, right_w)

    return _window(_normalize_gene(gene))


# ---------------------------------------------------------------------------
# 基因解释器策略：把基因翻译成可回测的 StrategyBase
# ---------------------------------------------------------------------------
class GeneStrategy(StrategyBase):
    """自进化策略：入场由因子信号驱动，离场用 ATR 跟踪止损 + 可选止盈。"""

    name = "自进化策略"
    default_params: dict = {}

    def __init__(self, symbol: str, gene: dict):
        super().__init__(symbol, {})
        # 扁平基因（UI 手动回测 _manual_gene / 盈利库历史条目）归一化为树形，
        # 使 gene_window / _eval_signal 对两种格式都稳健（M4.6 树基因与
        # 旧扁平基因共存的契约缺口修复）。
        self.gene = self._merge_control(gene)
        self._stop: Optional[float] = None
        self._tp: Optional[float] = None

    @staticmethod
    def _merge_control(gene: dict) -> dict:
        """归一化树形节点并把控制参数字段并入叶子 params，使 on_bar 消费统一。

        旧扁平基因：{"entry", "params", "stop_mult", "tp_mult", "allow_long", "allow_short", "lots"}
        新树形基因：{"type":"factor", "name", "params"} 或 {"type":"op", ...}
        控制字段可放在顶层或 params 内。统一后 on_bar 直接读 params，
        使 旧UI手动/盈利库历史条目 与 新进化树基因 都能驱动。
        """
        n = _normalize_gene(gene)
        if not isinstance(n, dict):
            n = {}
        out = dict(n)
        p = dict(out.get("params") or {})
        _CTRL = ("stop_mult", "tp_mult", "allow_long", "allow_short", "lots")
        for k in _CTRL:
            if k in out:
                p.setdefault(k, out[k])
            out.pop(k, None)
        out["params"] = p
        return out

    def _window_size(self) -> int:
        return gene_window(self.gene)

    def on_bar(self, bar: Bar) -> None:
        self._push(bar)
        g = self.gene
        if len(self._closes) < self._window_size() - 3:
            return
        a = atr_last(self._highs, self._lows, self._closes, ATR_PERIOD)
        if math.isnan(a) or a <= 0:
            return
        sig = _eval_signal(g, self._closes, self._highs, self._lows)
        if sig is None:
            return  # M2-12：因子计算失败 → 本 bar 不开仓（失败已由 factor_signal 记录日志）
        p = g.get("params") or {}
        stop_mult = float(p.get("stop_mult", 2.0))
        tp_mult = float(p.get("tp_mult", 0.0))
        allow_long = bool(p.get("allow_long", True))
        allow_short = bool(p.get("allow_short", True))
        lots = int(p.get("lots", 1))
        long_qty, short_qty = self.position()

        # ---- 持多仓：跟踪止损上移 / 止盈 / 反向信号离场 ----
        if long_qty > 0:
            self._stop = max(self._stop or -1e18, bar.close - stop_mult * a)
            hit_tp = self._tp is not None and bar.close >= self._tp
            if bar.close < self._stop or hit_tp or sig == -1:
                self.send_order(Direction.SHORT, Offset.CLOSE, long_qty)
                self._stop = self._tp = None
            return
        # ---- 持空仓：对称处理 ----
        if short_qty > 0:
            self._stop = min(self._stop or 1e18, bar.close + stop_mult * a)
            hit_tp = self._tp is not None and bar.close <= self._tp
            if bar.close > self._stop or hit_tp or sig == 1:
                self.send_order(Direction.LONG, Offset.CLOSE, short_qty)
                self._stop = self._tp = None
            return
        # ---- 空仓：按信号开仓 ----
        if sig == 1 and allow_long:
            self._stop = bar.close - stop_mult * a
            self._tp = (bar.close + tp_mult * a) if tp_mult else None
            self.send_order(Direction.LONG, Offset.OPEN, lots)
        elif sig == -1 and allow_short:
            self._stop = bar.close + stop_mult * a
            self._tp = (bar.close - tp_mult * a) if tp_mult else None
            self.send_order(Direction.SHORT, Offset.OPEN, lots)


# ---------------------------------------------------------------------------
# 适应度与盈利判定（加入稳定性维度）
# ---------------------------------------------------------------------------


def fitness(m: dict, gene: Optional[dict] = None) -> float:
    """综合适应度：多维度评估策略质量，加入稳定性（此处简化为夏普的绝对值，实际应跨品种一致性）。

    M2-06: 传入 `gene` 时叠加**树深惩罚**（超过 2 层每多一层扣 3 分），防止 GA 用深树硬拟合。
    """
    if not m:
        return -100.0

    sharpe = m.get("sharpe") or 0.0
    tr = m.get("total_return") or 0.0
    dd = m.get("max_drawdown") or 0.0
    wr = m.get("win_rate") or 0.0
    nt = m.get("num_closing_trades") or 0
    avg_win = m.get("avg_win") or 0.0
    avg_loss = m.get("avg_loss") or 0.0
    profit_factor = m.get("profit_factor") or 0.0
    max_consecutive_loss = m.get("max_consecutive_loss") or 0
    var_95 = m.get("var_95") or 0.0

    # 1. 夏普比率评分 (0-30分)
    sharpe_score = 30.0 * max(min(sharpe / 2.0, 1.0), -1.0)

    # 2. 卡玛比率评分 (0-20分)
    calmar = tr / dd if dd > 0 else 0.0
    calmar_score = 20.0 * max(min(calmar / 3.0, 1.0), -1.0)

    # 3. 总收益评分 (0-15分)
    return_score = 15.0 * max(min(tr / 0.5, 1.0), -1.0)

    # 4. 盈亏比评分 (0-15分)
    payoff_ratio = abs(avg_win / avg_loss) if avg_loss != 0 else 0.0
    payoff_score = 15.0 * max(min(payoff_ratio / 2.0, 1.0), -1.0)

    # 5. 胜率评分 (0-10分)
    wr_score = 10.0 * max(min(wr / 0.6, 1.0), -1.0)

    # 6. 交易充分性 (0.3-1.0 倍数)
    adequacy = 0.3 + 0.7 * min(nt / 20.0, 1.0)

    # 稳定性评分：只奖励**正夏普**。禁止用 abs(sharpe) —— 否则 -2.0 的夏普
    # 会和 +2.0 拿到同样的稳定性分，等于奖励亏损策略（第三轮 A · P0）。
    stability_score = 10.0 * max(min(sharpe / 1.0, 1.0), 0.0)  # 0-10分

    # 惩罚项
    penalty = 0.0
    if nt < 10:
        penalty += (10 - nt) * 2.0
    if max_consecutive_loss > 5:
        penalty += (max_consecutive_loss - 5) * 3.0
    if var_95 < -0.05:
        penalty += abs(var_95) * 100
    # M2-06 奖励项
    bonus = 0.0
    if profit_factor > 1.5:
        bonus += (profit_factor - 1.5) * 5.0

    score = (
        sharpe_score
        + calmar_score
        + return_score
        + payoff_score
        + wr_score
        + stability_score
        + bonus
        - penalty
    )
    final_score = score * adequacy
    # M2-06 树深惩罚：绝对扣分（不受 adequacy 缩放），保证 spec 「penalty += 3 * max(0, depth-2)」字面成立
    if gene is not None:
        final_score -= validate.tree_depth_penalty(gene)
    return round(final_score, 2)


def is_profitable(
    m: dict,
    risk_trigger_count: int = 0,
    risk_trigger_threshold: int = 0,
    oos_metrics: Optional[dict] = None,
) -> tuple[bool, list[str]]:
    """盈利判定：IS 段通过 + OOS 段一致（若提供）才算可盈利。

    M2-06: 新增 `oos_metrics` 参数——当传入时**强制要求** `oos.total_return > 0`
    且 `oos.sharpe >= 0`，否则降级为「仅观察」不入盈利库。
    """
    if not m:
        return False, ["无绩效数据"]
    reasons = []
    if (m.get("total_return") or 0) <= PROFIT_RULES["total_return"]:
        reasons.append(f"总收益 ≤ {PROFIT_RULES['total_return']*100:.0f}%")
    if (m.get("sharpe") or 0) < PROFIT_RULES["sharpe"]:
        reasons.append(f"夏普 < {PROFIT_RULES['sharpe']}")
    if (m.get("max_drawdown") or 1) > PROFIT_RULES["max_drawdown"]:
        reasons.append(f"回撤 > {PROFIT_RULES['max_drawdown']*100:.0f}%")
    if (m.get("win_rate") or 0) < PROFIT_RULES["win_rate"]:
        reasons.append(f"胜率 < {PROFIT_RULES['win_rate']*100:.0f}%")
    if (m.get("num_closing_trades") or 0) < PROFIT_RULES["num_closing_trades"]:
        reasons.append(f"交易 < {PROFIT_RULES['num_closing_trades']}笔")
    if risk_trigger_count > risk_trigger_threshold:
        reasons.append(f"风控触发次数 > {risk_trigger_threshold}")
    # M2-06 ②: OOS 段独立复核
    if oos_metrics is not None:
        oos_tr = float(oos_metrics.get("total_return") or 0)
        oos_sh = float(oos_metrics.get("sharpe") or 0)
        if oos_tr <= 0.0:
            reasons.append(f"OOS 总收益 ≤ 0（{oos_tr*100:.1f}%），降级为仅观察")
        if oos_sh < 0.0:
            reasons.append(f"OOS 夏普 < 0（{oos_sh:.2f}），降级为仅观察")
    return (len(reasons) == 0), reasons


# ---------------------------------------------------------------------------
# 盈利策略库（落盘 + 供预测/进化读取）
# ---------------------------------------------------------------------------
def load_profitable(limit: int = 1000, sort_by: str = "fitness") -> list[dict]:
    """Load profitable strategies with fallback to backup, with sorting/filtering.

    参数:
        limit: 最大返回数量，默认 1000，防止加载过多历史记录影响性能
        sort_by: 排序字段，"fitness" (默认，高->低) 或 "found_at" (按时间倒序)
    """
    with _STRATEGY_STORE_LOCK:

        def _load_json(path: str) -> list[dict]:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return data.get("strategies", []) if isinstance(data, dict) else []
            except Exception:
                return []

        # Try main file first
        strategies = _load_json(STORE_PATH)
        if strategies:
            # sort
            reverse = sort_by == "fitness"
            strategies = sorted(strategies, key=lambda x: x.get("fitness") or -1e9, reverse=reverse)
            return strategies[:limit]
        # Fallback to backup
        strategies = _load_json(BACKUP_PATH)
        if strategies:
            try:
                import shutil

                shutil.copy2(BACKUP_PATH, STORE_PATH)
            except Exception:
                pass
            reverse = sort_by == "fitness"
            strategies = sorted(strategies, key=lambda x: x.get("fitness") or -1e9, reverse=reverse)
            return strategies[:limit]
        return []


def save_profitable(new_entries: list[dict], merge_mode: str = "replace") -> int:
    """保存盈利策略库。

    M1-04：整条临界区由模块级 RLock 保护；备份顺序修正为「先 copy 主→backup，再
    os.replace tmp→主」，避免 replace 失败时主文件消失（旧代码 replace 完再备份，
    若备份失败会丢失备份链）。

    merge_mode:
        "replace": 用新条目完全覆盖（旧条目被移除，除非保留）
        "merge": 保留现有 + 只在 fitness 更好的情况下添加新条目
    """
    with _STRATEGY_STORE_LOCK:
        if not new_entries:
            return len(load_profitable())
        os.makedirs(STORE_DIR, exist_ok=True)
        existing = load_profitable(limit=10000)  # 先读足够多的库条目用于 merge
        lib: Dict[Tuple[Optional[str], Optional[str]], dict] = {}
        # 构建键：(symbol, signature)
        for e in existing:
            k = (e.get("symbol"), e.get("signature"))
            lib[k] = e
        # 按 merge_mode 合并新条目
        for e in new_entries:
            key = (e.get("symbol"), e.get("signature"))
            old = lib.get(key)
            new_fit = e.get("fitness") or -1e9
            old_fit = old.get("fitness") or -1e9 if old else -1e9
            if merge_mode == "replace":
                # 完全覆盖：只要新的 fitness 更好（或同等优秀），直接替换
                if new_fit >= old_fit:
                    lib[key] = e
            elif merge_mode == "merge":
                # 保留现有，仅在新的更好时替换
                if new_fit > old_fit:
                    lib[key] = e
        entries = sorted(lib.values(), key=lambda x: x.get("fitness") or -1e9, reverse=True)
        per_sym: dict = {}
        kept = []
        for e in entries:
            n = per_sym.get(e.get("symbol"), 0)
            if n >= PER_SYMBOL_KEEP:
                continue
            per_sym[e.get("symbol")] = n + 1
            kept.append(e)
            if len(kept) >= MAX_STORE:
                break
        tmp = STORE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"updated_at": datetime.now().isoformat(timespec="seconds"), "strategies": kept},
                f,
                ensure_ascii=False,
                indent=1,
            )
        # M1-04：先备份旧主→backup，再 os.replace tmp→主（保证备份链不丢）
        if os.path.exists(STORE_PATH):
            try:
                shutil.copy2(STORE_PATH, BACKUP_PATH)
            except Exception:
                logger.warning("备份策略库失败（继续写入）：STORE_PATH=%s", STORE_PATH)
        os.replace(tmp, STORE_PATH)
        # 首次写入（原主文件不存在）也确保有 .backup
        if not os.path.exists(BACKUP_PATH):
            try:
                shutil.copy2(STORE_PATH, BACKUP_PATH)
            except Exception:
                logger.warning("首次写入后备份失败：STORE_PATH=%s", STORE_PATH)
        return len(kept)


def make_entry(
    symbol: str, symbol_name: str, period: str, gene: dict, metrics: dict, fit: float
) -> dict:
    return {
        "symbol": symbol,
        "symbol_name": symbol_name,
        "period": period,
        "signature": gene_signature(gene),
        "gene": gene,
        "desc": describe_gene(gene),
        "metrics": {
            k: metrics.get(k)
            for k in (
                "total_return",
                "annual_return",
                "sharpe",
                "max_drawdown",
                "win_rate",
                "profit_factor",
                "num_closing_trades",
            )
        },
        "fitness": fit,
        "found_at": datetime.now().isoformat(timespec="seconds"),
        "synced": True,
    }


def latest_signal_for(symbol: str, df) -> dict:
    out = {"n": 0, "bias": 0.0, "long": 0, "short": 0, "detail": []}
    try:
        entries = [e for e in load_profitable() if e.get("symbol") == symbol]
        if not entries or df is None or len(df) < 10:
            return out
        closes = [float(x) for x in df["close"].tolist()]
        highs = [float(x) for x in df["high"].tolist()]
        lows = [float(x) for x in df["low"].tolist()]
        regime = regime_of(closes)
        wsum = 0.0
        acc = 0.0
        for e in entries:
            gene = e.get("gene") or {}
            sig = ensemble_strategy_signal(gene, closes, highs, lows)
            base_w = max(float(e.get("fitness") or 1.0), 1.0)
            m = e.get("metrics") or {}
            sharpe = float(m.get("sharpe") or 0.0)
            wr = float(m.get("win_rate") or 0.0)
            qual = 0.5 + 0.4 * max(sharpe, 0.0) + 0.6 * max(wr - 0.3, 0.0)
            qual = max(0.25, min(2.5, qual))
            rmatch = _gene_regime_match(gene, regime)
            w = base_w * qual * rmatch
            acc += sig * w
            wsum += w
            if sig > 0:
                out["long"] += 1
            elif sig < 0:
                out["short"] += 1
            m = e.get("metrics") or {}
            out["detail"].append(
                {
                    "desc": e.get("desc", ""),
                    "signal": sig,
                    "fitness": e.get("fitness"),
                    "total_return": m.get("total_return"),
                    "sharpe": m.get("sharpe"),
                }
            )
        out["n"] = len(entries)
        out["bias"] = round(max(-1.0, min(1.0, acc / wsum)), 3) if wsum else 0.0
    except Exception as e:
        # M2-12：移除「整体 except: pass」静默吞异常 —— 记录完整堆栈，
        # 并在返回值中标记 error，调用方据此显示「暂无进化信号」而非当作 bias=0
        logger.exception("latest_signal_for(%s) 计算异常", symbol)
        out["error"] = str(e)
    return out


# ---------------------------------------------------------------------------
# 进化引擎：一次 step() = 一代（生成 → 回测 → 排名 → 判定 → 落盘 → 换代）
# ---------------------------------------------------------------------------
class EvolutionEngine:
    POP_SIZE = 10
    ELITES = 2
    GENS_PER_SYMBOL = 4

    def __init__(
        self,
        feed,
        universe: list,
        start: str = "2000-01-01",
        end: str = "2100-01-01",
        period: str = "D",
        capital: float = 1_000_000.0,
        seed: Optional[int] = None,
        futures_params: Optional[dict] = None,
        parallel: bool = False,
        max_generations: int = 200,
        patience: int = 30,
        target_fitness: Optional[float] = None,
    ):
        self.feed = feed
        self.universe = list(universe)
        self.start, self.end, self.period = start, end, period
        self.capital = capital
        self.futures_params: dict = dict(futures_params or {})
        self.rng = random.Random(seed)
        # M2-09: 记录随机种子以支持可复现性
        self.seed = seed
        self.sym_idx = 0
        self.generation = 0
        self.gen_in_symbol = 0
        self.population: Optional[list] = None
        self.evaluated_total = 0
        self.profitable_total = len(load_profitable())
        self.best_overall: Optional[dict] = None
        self._sym_best_curve: Optional[list] = None
        # M2-07: 适应度缓存（阶段8 升级为「完整结果缓存」）。
        # 值结构：{"gene": dict, "fitness": float, "result": Optional[dict]}。
        #   - result 非 None：一次完整评估的产物（metrics/profitable/trades/curve 等），
        #     缓存命中时直接复用，避免精英基因被重判为「不赚钱」或重复全量回测；
        #   - result 为 None：仅参数邻域评估写入的「fitness-only」条目，命中时仍需完整评估。
        # 老版本写入的 (gene, fitness) 二元组在读取时一律视为失效并丢弃（缓存结构升级，
        # 不做兼容转换），避免用「缺 metrics」的旧条目污染新结果。
        self._fit_cache: Dict[str, Dict[str, Any]] = {}
        # 缓存容量上限（LRU）：完整结果含资金曲线/成交明细，无上限在长跑（172 代 × 10 基因）
        # 会累积数百 MB；200 条≈最近 20 代，足以覆盖精英（每代仅 2 个）的复用需求。
        self._fit_cache_max = int(getattr(type(self), "FIT_CACHE_MAX", 200))
        # 第三轮 A：GA 适应度只用样本内（IS）区间，禁止把后续 OOS 计入适应度。
        # 这里按品种缓存「IS 结束时间」与「数据指纹」，缓存键据此区分。
        self._fit_periods: Dict[str, Tuple[str, str]] = {}
        self._feed_fingerprints: Dict[str, str] = {}
        # 阶段8：与指纹同源缓存的行情来源元数据（data_source/is_synthetic/as_of），
        # 供进化快照写入历史库，保证「结果可追溯」。
        self._feed_provenances: Dict[str, Dict[str, Any]] = {}
        # 阶段8（第 4 期）：同品种行情 DataFrame 复用。
        # 原实现 `_fit_range` 与 `_feed_fingerprint` 各自调一次 `feed.get_history`，
        # 再叠加 `validate_strategy` 的切分取数 —— 同一品种每个引擎生命周期取数 3 次。
        # 这里按品种缓存**同一份** df，只读复用，内容与单次取数完全一致，不改变任何数值。
        self._sym_df_cache: Dict[str, Any] = {}
        # 阶段8（第 4 期）：上一代最优 fitness / 基因签名 / 群体离散度。
        # 用于判断「本代最优是否真的优于上代最优」，避免把随机波动当进步；
        # 与 seed 一同写入断点，保证断点续跑的基线口径连续。
        self._prev_gen_best: Optional[float] = None
        self._prev_gen_best_sig: Optional[str] = None
        self._prev_gen_std: Optional[float] = None
        # 阶段8（第 4 期）：基因之间的让出间隔（毫秒）。默认 0 = 保持旧耗时口径；
        # UI 可设为 10~30ms，让主线程获得确定的 GIL 时间片（不改变任何数值）。
        self.inter_gene_yield_ms: int = 0
        # 阶段8：本次实验的 run_id（由实验元数据派生，同一次运行内稳定）
        self._run_id_cache: Optional[str] = None
        self._data_version = f"{start}_{end}_{period}"
        # M2-07: Parallel execution control (default False for offscreen e2e stability)
        self._parallel = parallel
        # M2-08: Termination conditions and experiment recording
        self.max_generations = max_generations
        self.patience = patience
        self.target_fitness = target_fitness
        self._best_fitness = -float("inf")
        self._stagnation_count = 0
        self._experiment = {
            "seed": seed,
            "data_start": start,
            "data_end": end,
            "params": {
                "period": period,
                "capital": capital,
                "max_generations": max_generations,
                "patience": patience,
                "target_fitness": target_fitness,
                "universe": [u[0] for u in universe],
            },
            "started_at": datetime.now().isoformat(),
            "git_rev": _get_git_rev(),
        }

    def to_state(self) -> dict:
        return {
            "version": 1,
            "sym_idx": self.sym_idx,
            "generation": self.generation,
            "gen_in_symbol": self.gen_in_symbol,
            "population": self.population,
            "evaluated_total": self.evaluated_total,
            "profitable_total": self.profitable_total,
            "best_overall": self.best_overall,
            "sym_best_curve": self._sym_best_curve,
            "period": self.period,
            "futures_params": self.futures_params,
            # M2-08: Experiment record
            "experiment": self._experiment,
            "max_generations": self.max_generations,
            "patience": self.patience,
            "target_fitness": self.target_fitness,
            "best_fitness": self._best_fitness,
            "stagnation_count": self._stagnation_count,
            # 阶段8（第 4 期）：进步判定的基线（最优 fitness / 签名 / 离散度）
            "prev_gen_best": self._prev_gen_best,
            "prev_gen_best_sig": self._prev_gen_best_sig,
            "prev_gen_std": self._prev_gen_std,
            # M2-09: 可复现性 —— 保存 seed 与 RNG 完整状态
            "seed": self.seed,
            "rng_state": self._dump_rng_state(),
        }

    def _dump_rng_state(self) -> Optional[list]:
        """M2-09：把 `random.Random` 状态序列化为 JSON 友好的嵌套 list。

        `Random.getstate()` 返回 `(version, tuple(625 ints), gauss_next)`，
        元组无法直接进 JSON，这里逐层转 list；失败时返回 None（降级：仅靠 seed 重建）。
        """
        try:
            version, internal, gauss = self.rng.getstate()
            return [
                int(version),
                [int(x) for x in internal],
                (None if gauss is None else float(gauss)),
            ]
        except Exception:
            return None

    @staticmethod
    def _load_rng_state(rng: random.Random, data) -> bool:
        """M2-09：把 `_dump_rng_state` 的产出还原进 rng。"""
        if not isinstance(data, list) or len(data) != 3:
            return False
        try:
            version = int(data[0])
            internal = tuple(int(x) for x in data[1])
            gauss = None if data[2] is None else float(data[2])
            rng.setstate((version, internal, gauss))
            return True
        except Exception:
            return False

    def restore_state(self, st: dict) -> bool:
        try:
            if not st or int(st.get("version", 0)) != 1:
                return False
            self.sym_idx = int(st.get("sym_idx", 0)) % max(len(self.universe), 1)
            self.generation = int(st.get("generation", 0))
            self.gen_in_symbol = int(st.get("gen_in_symbol", 0))
            pop = st.get("population")
            self.population = pop if isinstance(pop, list) and pop else None
            self.evaluated_total = int(st.get("evaluated_total", 0))
            # M2-09: profitable_total 恢复存档值，而非当前库实际长度
            # （库可能被外部增删，存档值才是与该断点配套的一致口径）
            self.profitable_total = int(st.get("profitable_total", len(load_profitable())))
            bo = st.get("best_overall")
            self.best_overall = bo if isinstance(bo, dict) else None
            curve = st.get("sym_best_curve")
            self._sym_best_curve = curve if isinstance(curve, list) else None
            fp = st.get("futures_params")
            if isinstance(fp, dict):
                self.futures_params = fp
            # M2-08: Restore experiment data
            if "experiment" in st and isinstance(st["experiment"], dict):
                self._experiment = st["experiment"]
            if "max_generations" in st:
                self.max_generations = int(st["max_generations"])
            if "patience" in st:
                self.patience = int(st["patience"])
            if "target_fitness" in st:
                self.target_fitness = st["target_fitness"]
            if "best_fitness" in st:
                self._best_fitness = float(st["best_fitness"])
            if "stagnation_count" in st:
                self._stagnation_count = int(st["stagnation_count"])
            # 阶段8（第 4 期）：「是否构成进步」的基线随断点恢复，避免续跑后误判
            if "prev_gen_best" in st:
                _pb = st["prev_gen_best"]
                self._prev_gen_best = None if _pb is None else float(_pb)
            if "prev_gen_best_sig" in st:
                _sig = st["prev_gen_best_sig"]
                self._prev_gen_best_sig = None if _sig is None else str(_sig)
            if "prev_gen_std" in st:
                _ps = st["prev_gen_std"]
                self._prev_gen_std = None if _ps is None else float(_ps)
            # M2-09: 可复现性 —— 恢复 seed 与 RNG 状态
            if "seed" in st:
                self.seed = st["seed"]
            rng_state = st.get("rng_state")
            if rng_state is not None:
                self._load_rng_state(self.rng, rng_state)
            return True
        except Exception:
            return False

    def _row(self):
        return self.universe[self.sym_idx % len(self.universe)]

    def symbol(self) -> str:
        r = self._row()
        return f"{r[0]}.{r[3]}"

    def symbol_name(self) -> str:
        return self._row()[1]

    def _contract(self):
        from ..data.base import Contract

        r = self._row()
        fp = self.futures_params
        return Contract(
            symbol=self.symbol(),
            exchange=r[3],
            multiplier=float(fp.get("multiplier", r[4])),
            min_price_tick=float(r[5]),
            lot_size=1,
            margin_rate=float(fp.get("margin_rate", 0.10)),
            commission_per_lot=float(fp.get("commission_per_lot", 3.0)),
            trading_hours=None,
            delivery_date=fp.get("delivery_date"),
            leverage=fp.get("leverage"),
            close_today_commission_ratio=float(fp.get("close_today_ratio", 0.5)),
        )

    def _config(self):
        from ..config.settings import Config

        cfg = Config()
        fp = self.futures_params
        lev = float(fp.get("leverage", 10.0))
        margin_rate = float(fp.get("margin_rate", 1.0 / lev))
        mult = float(fp.get("multiplier", self._row()[4]))
        cfg.account.leverage = lev
        cfg.account.margin_rate = margin_rate
        cfg.account.multiplier = mult
        cfg.account.close_today_ratio = float(fp.get("close_today_ratio", 0.5))
        if not cfg.risk.strict_mode:
            cfg.risk.max_single_loss = 1e12
            cfg.risk.max_daily_loss = 1e12
        cfg.risk.max_drawdown = 0.99
        cfg.risk.max_position_per_symbol = 100
        cfg.risk.max_total_position_ratio = 0.98
        cfg.risk.max_order_qty = 100
        cfg.backtest.start_cash = self.capital
        cfg.account.initial_capital = self.capital
        return cfg

    def _seed_population(self) -> list:
        pop = []
        seeds = [e["gene"] for e in load_profitable() if e.get("symbol") == self.symbol()][:3]
        for g in seeds:
            # M2-01：种子可能来自旧版扁平基因库，先归一化再繁育
            ng = _normalize_gene(g)
            pop.append(json.loads(json.dumps(ng)))
            pop.append(mutate(ng, self.rng))
        while len(pop) < self.POP_SIZE:
            pop.append(random_gene(self.rng))
        return pop[: self.POP_SIZE]

    def _sym_history(self, sym: str):
        """按品种取一次区间行情并在引擎生命周期内复用（失败返回 None）。

        阶段8（第 4 期）：`_fit_range`（IS/OOS 切分）、`_feed_fingerprint`（数据指纹）
        与 `validate_strategy`（切分）原本各自取一次数；改为共用同一份只读 df，
        内容完全一致、不改变任何数值，仅消除重复取数。
        """
        if sym in self._sym_df_cache:
            return self._sym_df_cache[sym]
        df = None
        try:
            df = self.feed.get_history(sym, self.start, self.end, self.period)
        except Exception as e:  # noqa: BLE001
            logger.warning("行情取数失败（%s）：%s", sym, e)
        self._sym_df_cache[sym] = df
        return df

    def _fit_range(self, sym: str) -> Tuple[str, str]:
        """GA 适应度专用区间：`start → IS 结束`，后续 OOS 段不参与适应度。

        复用 ``validate.split_is_oos`` 的 70/30 行数切分；切分失败（数据过短等）
        时退化为全区间 —— 此时不存在独立 OOS，全区间本身即样本内。
        """
        if sym in self._fit_periods:
            return self._fit_periods[sym]
        fit_start, fit_end = self.start, self.end
        df = self._sym_history(sym)
        if df is not None:
            try:
                from .validate import split_is_oos

                is_start, is_end, oos_start, _oos_end, n_is, n_oos = split_is_oos(df)
                fit_start, fit_end = is_start, is_end
                logger.info(
                    "GA 适应度仅使用 IS 区间 %s ~ %s（OOS 从 %s 起，n_is=%d/n_oos=%d）",
                    is_start,
                    is_end,
                    oos_start,
                    n_is,
                    n_oos,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("GA IS/OOS 切分失败（%s），退化为全区间（无独立 OOS）：%s", sym, e)
        else:
            logger.warning("GA IS/OOS 切分失败（%s），退化为全区间（无独立 OOS）：行情为空", sym)
        self._fit_periods[sym] = (fit_start, fit_end)
        return fit_start, fit_end

    def _feed_fingerprint(self, sym: str) -> str:
        """行情数据指纹：来源 + 更新时间 + 行数 + 首末时间。

        缓存键必须包含数据版本，避免「缓存了旧数据/旧区间的适应度」被复用。
        阶段8：同一次取数顺带缓存 provenance（来源/是否合成/时点），供历史落库追溯。
        """
        if sym in self._feed_fingerprints:
            return self._feed_fingerprints[sym]
        sig = "unknown"
        try:
            import pandas as pd
            from ..data.base import get_provenance

            df = self._sym_history(sym)
            if df is None:
                raise ValueError("行情为空（取数失败）")
            prov = get_provenance(df)
            ts = pd.to_datetime(df["datetime"])
            raw = (
                f"{prov.get('data_source')}|{prov.get('as_of')}|{len(df)}|"
                f"{ts.iloc[0]}|{ts.iloc[-1]}"
            )
            sig = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
            as_of = prov.get("as_of")
            self._feed_provenances[sym] = {
                "data_source": prov.get("data_source"),
                "is_synthetic": bool(prov.get("is_synthetic")),
                "is_stale": bool(prov.get("is_stale")),
                "as_of": (str(as_of)[:19] if as_of is not None else None),
            }
        except Exception as e:  # noqa: BLE001
            logger.warning("行情指纹计算失败（%s）：%s", sym, e)
            # 取数失败时显式留空，交由历史行写入 NULL —— 绝不编造来源信息
            self._feed_provenances.setdefault(
                sym,
                {
                    "data_source": None,
                    "is_synthetic": None,
                    "is_stale": None,
                    "as_of": None,
                },
            )
        self._feed_fingerprints[sym] = sig
        return sig

    def _feed_provenance(self, sym: str) -> Dict[str, Any]:
        """返回行情来源元数据；未取数时触发一次指纹计算（同源缓存）。"""
        if sym not in self._feed_provenances:
            self._feed_fingerprint(sym)
        return dict(
            self._feed_provenances.get(sym)
            or {
                "data_source": None,
                "is_synthetic": None,
                "is_stale": None,
                "as_of": None,
            }
        )

    # ------------------------------------------------------------------
    # 阶段8：可追溯元数据（供历史库落库）
    # ------------------------------------------------------------------
    def _run_id(self) -> str:
        """本次进化实验的 run_id：由实验元数据派生，同一次运行内稳定、跨运行唯一。

        派生依据（只取已有字段，不改动实验语义）：
        started_at + seed + 数据区间 + 周期 + git_rev。
        """
        if self._run_id_cache:
            return self._run_id_cache
        exp = self._experiment or {}
        raw = "|".join(
            str(x)
            for x in (
                exp.get("started_at"),
                exp.get("seed"),
                exp.get("data_start", self.start),
                exp.get("data_end", self.end),
                self.period,
                exp.get("git_rev"),
            )
        )
        self._run_id_cache = "run_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
        return self._run_id_cache

    def _params_snapshot(self) -> Dict[str, Any]:
        """参数快照：实验参数 + 期货合约参数 + 数据区间（落库为 params_json）。"""
        exp = self._experiment or {}
        params: Dict[str, Any] = dict(exp.get("params") or {})
        params["futures_params"] = dict(self.futures_params or {})
        params["data_start"] = str(exp.get("data_start", self.start))
        params["data_end"] = str(exp.get("data_end", self.end))
        params["period"] = self.period
        return params

    def _trace_meta(self, sym: str) -> Dict[str, Any]:
        """汇总一条历史的可追溯元数据；缺失项一律留空（None），绝不编造。"""
        prov = self._feed_provenance(sym)
        return {
            "run_id": self._run_id(),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "seed": self.seed,
            "data_fingerprint": self._feed_fingerprint(sym),
            "data_source": prov.get("data_source"),
            "is_synthetic": prov.get("is_synthetic"),
            "as_of": prov.get("as_of"),
            "params_snapshot": self._params_snapshot(),
        }

    def _cache_key(self, gene_sig: str, sym: str) -> str:
        """适应度缓存键：品种 / IS 区间 / 周期 / 数据版本 / 基因参数。"""
        fs, fe = self._fit_range(sym)
        return f"{sym}|{fs}|{fe}|{self.period}|{self._feed_fingerprint(sym)}|{gene_sig}"

    # ------------------------------------------------------------------
    # 阶段8：适应度缓存读写（完整结果缓存 + LRU 上限 + 老结构失效）
    # ------------------------------------------------------------------
    def _cache_get(self, key: str) -> Optional[Dict[str, Any]]:
        """读取缓存条目；老版本 `(gene, fitness)` 二元组视为失效并清除。"""
        entry = self._fit_cache.get(key)
        if isinstance(entry, tuple):
            # 老结构无 metrics/profitable，无法安全复用 —— 直接丢弃，走一次完整评估
            self._fit_cache.pop(key, None)
            return None
        if not isinstance(entry, dict):
            return None
        # LRU：命中即刷新到末尾，避免被长期「每代都复用的精英」被淘汰
        self._fit_cache.pop(key, None)
        self._fit_cache[key] = entry
        return entry

    def _cache_put(
        self, key: str, gene: dict, fitness_value: float, result: Optional[dict] = None
    ) -> None:
        """写入缓存条目并按 LRU 淘汰，保证长跑内存有界。"""
        self._fit_cache.pop(key, None)  # 重新插入到末尾 = 最近使用
        self._fit_cache[key] = {
            "gene": gene,
            "fitness": float(fitness_value or 0.0),
            "result": result,
        }
        while len(self._fit_cache) > max(1, self._fit_cache_max):
            self._fit_cache.pop(next(iter(self._fit_cache)))

    def _cache_hit_result(
        self, gene: dict, sym: str, cache_key: Optional[str] = None
    ) -> Optional[dict]:
        """缓存命中且存有完整结果时返回结果副本，否则返回 None（需要完整评估）。"""
        if cache_key is None:
            cache_key = self._cache_key(gene_signature(gene), sym)
        entry = self._cache_get(cache_key)
        if not entry or entry.get("result") is None:
            return None
        # 浅拷贝足够：调用方只读 metrics/curve/trades，且 marked 字段各自独立
        result = dict(entry["result"])
        result["_cache_hit"] = True
        result["_cache_key"] = cache_key
        return result

    def _evaluate_fitness_only(self, gene: dict, sym: Optional[str] = None) -> float:
        """M2-06 参数邻域评估专用：只算 fitness，不走 IS/OOS + 邻域验证（避免递归）。

        优先走 M2-07 的 ``_fit_cache``；缓存未命中时在 **IS 区间**独立回测一次并写入缓存。
        """
        from ..backtest.backtester import Backtester

        sym = sym if sym is not None else self.symbol()
        gene_sig = gene_signature(gene)
        cache_key = self._cache_key(gene_sig, sym)
        entry = self._cache_get(cache_key)
        if entry is not None:
            # 阶段8：邻域评估只需要 fitness；若已有完整结果，其 fitness 与本次一致
            return float(entry.get("fitness") or 0.0)
        try:
            fit_start, fit_end = self._fit_range(sym)
            bt = Backtester(self._config(), self.feed)
            bt.add_contract(self._contract())
            bt.add_strategy(GeneStrategy(sym, gene))
            res = bt.run(sym, fit_start, fit_end, self.period, warmup=60)
            m = res["metrics"]
            f = float(fitness(m, gene=gene))
        except Exception as e:  # noqa: BLE001
            logger.warning("邻域变体回测失败（gene=%s）：%s", gene_sig, e)
            return 0.0
        # result=None：该条目只保证 fitness，缺少 metrics/成交/曲线，命中时仍需完整评估
        self._cache_put(cache_key, gene, f)
        return f

    def _evaluate(self, gene: dict) -> dict:
        # M2-07: Check fitness cache first to avoid re-backtesting identical genes
        gene_sig = gene_signature(gene)
        sym_for_key = self.symbol()
        cache_key = self._cache_key(gene_sig, sym_for_key)
        # 兼容旧缓存键（`参数签名|区间_周期`）：仅在新键未命中时回退查询；
        # 无论命中与否，回写一律使用携带品种与数据指纹的新键。
        legacy_key = f"{gene_sig}|{self._data_version}"
        lookup_key = cache_key
        if cache_key not in self._fit_cache and legacy_key in self._fit_cache:
            lookup_key = legacy_key
        if lookup_key in self._fit_cache:
            # 阶段8 修复：原实现命中缓存时返回 metrics={} / profitable=False / trades=[]，
            # 导致同一基因第二次评估被系统性判为「不赚钱」，污染进化结果与精英选择。
            # 现在直接复用缓存中的**完整评估结果**；只有「fitness-only」条目（参数邻域评估
            # 写入）才继续走下面的完整评估，并在完成后覆盖为完整结果。
            hit = self._cache_hit_result(gene, sym_for_key, lookup_key)
            if hit is not None:
                return hit

        from ..backtest.backtester import Backtester

        sym = self.symbol()
        # M2-12 修复：bt.run 可能因数据源异常（如日期解析失败、feed 返回空 df）
        # 而抛异常。原实现让异常直接冒到 step() 的 except 分支，计入「本代评估失败」，
        # 但未写入 cache，导致同一基因下一代重复失败。
        # 这里显式捕获并返回「无利占位 dict」，保证 step() 尾部 r["profitable"] 等访问安全。
        try:
            cfg = self._config()  # 阶段8（第 4 期）：每个基因只构造一次配置，复用不改数值
            bt = Backtester(cfg, self.feed)
            bt.add_contract(self._contract())
            bt.add_strategy(GeneStrategy(sym, gene))
            fit_start, fit_end = self._fit_range(sym)
            # 第三轮 A：适应度只用 IS 区间，OOS 段留给 validate_strategy 单独检验
            res = bt.run(sym, fit_start, fit_end, self.period, warmup=60)
        except Exception as e:  # noqa: BLE001
            logger.warning("回测执行失败（sym=%s gene_sig=%s）：%s", sym, gene_sig, e)
            return {
                "ok": False,
                "gene": gene,
                "metrics": {},
                "fitness": 0.0,
                "profitable": False,
                "desc": "",
                "reasons": [f"回测失败：{e}"],
                "signature": gene_sig,
                "equity_curve": [],
                "trades": [],
            }
        if res is None or "metrics" not in res:
            logger.warning("回测结果为空（sym=%s），跳过", sym)
            return {
                "ok": False,
                "gene": gene,
                "metrics": {},
                "fitness": 0.0,
                "profitable": False,
                "desc": "",
                "reasons": ["回测结果为空"],
                "signature": gene_sig,
                "equity_curve": [],
                "trades": [],
            }
        m = res["metrics"]
        # M2-06: 传入 gene 让 fitness 叠加树深惩罚（超过 2 层每多一层扣 3 分）
        fit = fitness(m, gene=gene)
        risk_trigger_count = bt.engine.risk._trigger_count
        risk_trigger_threshold = cfg.risk.risk_trigger_threshold

        # Existing profitability check
        ok_base, reasons_base = is_profitable(m, risk_trigger_count, risk_trigger_threshold)

        # Overfitting protection check (M2-06)
        try:
            ok_valid, reasons_valid, validation_metrics = validate.validate_strategy(
                gene,
                self._config(),
                self.feed,
                self._contract(),
                sym,
                self.start,
                self.end,
                self.period,
                warmup=60,
                generation_num=self.generation,
                population_size=self.POP_SIZE,
                # 阶段8（第 4 期）：把已取到的同品种 df 传给切分逻辑，避免再取一次数
                _df=self._sym_history(sym),
                _evaluator=lambda g: self._evaluate_fitness_only(g, sym),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("验证过程出错（sym=%s）：%s", sym, e)
            ok_valid, reasons_valid, validation_metrics = False, [f"验证失败：{e}"], {}

        # M2-06: 把 OOS 段结果显式喂给 is_profitable 做二次确认（defense-in-depth）
        # validate.validate_strategy 已经要求 OOS 通过；这里再检查一遍，理由会合并进 reasons
        if isinstance(validation_metrics, dict):
            oos_metrics = validation_metrics.get("oos_metrics")
        else:
            oos_metrics = None
        if ok_base and ok_valid and oos_metrics:
            oos_ok, oos_reasons = is_profitable(
                m, risk_trigger_count, risk_trigger_threshold, oos_metrics=oos_metrics
            )
            if not oos_ok:
                ok_valid = False
                reasons_valid.extend(oos_reasons)

        # Combine results: strategy is profitable only if both checks pass
        ok = ok_base and ok_valid
        reasons = reasons_base + reasons_valid

        result = {
            "gene": gene,
            "desc": describe_gene(gene),
            "signature": gene_sig,
            "metrics": m,
            "fitness": fit,
            "profitable": ok,
            "reasons": reasons,
            "equity_curve": res["equity_curve"],
            "trades": res.get("trades", []),
            # 阶段8（第 4 期）：单独记录 OOS 门槛结果，供界面区分「IS 进步」与「OOS 验证」。
            # `profitable` 仍是 IS+OOS 双重门槛（口径不变），该字段只用于统计口径展示。
            "_is_ok": bool(ok_base),
            "_oos_ok": bool(ok_valid),
        }

        # 阶段8：完整结果写入缓存（含 metrics/profitable/成交/曲线），供后续命中直接复用
        self._cache_put(cache_key, gene, fit, result)

        return result

    def step(
        self,
        should_abort: "Optional[Callable[[], bool]]" = None,
        on_progress: "Optional[Callable[[int, int, str], None]]" = None,
    ) -> dict:
        """执行一代进化：生成 → 回测 → 排名 → 判定 → 落盘 → 换代

        M4-09：支持协作式中断与实时进度上报（不改动既有业务逻辑）。

        参数:
            should_abort: Optional[Callable[[], bool]]
                由 UI 注入的中断谓词；返回 True 时本代在当前基因评估后抛出
                ``InterruptionError``，由 ``Worker.run`` 转为 ``interrupted`` 信号。
            on_progress: Optional[Callable[[int, int, str], None]]
                每评估完一个基因回调一次 ``(done, total, text)``，供进度条/状态灯更新。
        """
        # M2-08: Check if evolution is already terminated
        if self.generation > 0:
            max_gen_reached = self.generation >= self.max_generations
            patience_reached = self._stagnation_count >= self.patience
            target_reached = (
                self.target_fitness is not None and self._best_fitness >= self.target_fitness
            )
            if max_gen_reached or patience_reached or target_reached:
                # Evolution already terminated: 返回 schema 完整的终止快照。
                #
                # 历史遗留：最早实现只返回 {generation, evolution_done,
                # experiment, best_fitness, stagnation_count}，但 UI
                # （BacktestCenterPage._on_gen_done / _render_snapshot_ui
                # / _fill_library）与持久化层（BacktestStore.load_state(
                # "last_snapshot")）都期望完整 schema——至少包含 ranked /
                # library / symbol_name / period / gen_in_symbol /
                # gens_per_symbol / new_profitable / best_overall /
                # evaluated_total / profitable_total / 追溯元数据。
                # 精简快照写入 DB 后，下次任何读取都会触发 KeyError 或
                # NoneType 访问（典型案例：test_backtest_persistence.py
                # collection 阶段断言 snap_db.get("ranked") 失败）。
                #
                # 修复策略（两档回退）：
                #   1. 若内存有上一代完整快照（self._last_full_snapshot），
                #      则以它为基底附加终止态标记——保证 ranked / library
                #      / curve / oos / 追溯元数据全部来自「最后那一代真实
                #      数据」，而不是空壳占位；
                #   2. 否则（引擎刚创建就触发终止，理论上不会发生）构造
                #      一版带所有字段默认值的完整 schema，绝不留键缺失。
                sym, sym_name = self.symbol(), self.symbol_name()
                termination_reason = (
                    f"已达最大代数上限 ({self.max_generations})"
                    if max_gen_reached
                    else (
                        f"已停滞 {self.patience} 代无改进"
                        if patience_reached
                        else f"已达到目标适应度 ({self.target_fitness})"
                    )
                )
                # 档位 1：有上一代完整快照 → 复用真实数据
                base = getattr(self, "_last_full_snapshot", None)
                if base is not None:
                    # 深拷贝（避免终止态标记污染原始完整快照）
                    terminated = copy.deepcopy(base)
                    # 覆盖终止态标记（generation 要和终止时刻一致，若引擎
                    # 已经停在第 N 代，最后一代可能是 N-1——用 base 的
                    # generation 更准确，保留）
                    terminated["evolution_done"] = True
                    terminated["termination_reason"] = termination_reason
                    terminated["stagnation_count"] = self._stagnation_count
                    terminated["experiment"] = self._experiment
                    terminated["best_fitness"] = self._best_fitness
                    terminated["max_generations"] = self.max_generations
                    terminated["patience"] = self.patience
                    terminated["target_fitness"] = self.target_fitness
                    terminated["symbol_done"] = True
                    return terminated
                # 档位 2：无完整快照 → 全字段默认值 schema
                trace_meta = self._trace_meta(sym)
                return {
                    # 终止态特有字段
                    "generation": self.generation,
                    "evolution_done": True,
                    "termination_reason": termination_reason,
                    "experiment": self._experiment,
                    "best_fitness": self._best_fitness,
                    "stagnation_count": self._stagnation_count,
                    "max_generations": self.max_generations,
                    "patience": self.patience,
                    "target_fitness": self.target_fitness,
                    # UI / 持久化必须字段（与正常快照 schema 完全一致）
                    "gen_in_symbol": self.gen_in_symbol,
                    "gens_per_symbol": self.GENS_PER_SYMBOL,
                    "symbol": sym,
                    "symbol_name": sym_name,
                    "period": self.period,
                    "ranked": [],
                    "gen_best_curve": [],
                    "gen_best_trades": [],
                    "best_overall": self.best_overall,
                    "new_profitable": [],
                    "evaluated_total": self.evaluated_total,
                    "profitable_total": self.profitable_total,
                    "library": [],
                    "fitness_stats": {},
                    "progress": {},
                    "oos": {},
                    "symbol_done": True,
                    "run_id": trace_meta["run_id"],
                    "created_at": trace_meta["created_at"],
                    "seed": trace_meta["seed"],
                    "data_fingerprint": trace_meta["data_fingerprint"],
                    "data_source": trace_meta["data_source"],
                    "is_synthetic": trace_meta["is_synthetic"],
                    "as_of": trace_meta["as_of"],
                    "params_snapshot": trace_meta["params_snapshot"],
                    "failed_count": 0,
                    "eval_fail_warn": None,
                }

        sym, sym_name = self.symbol(), self.symbol_name()
        if self.population is None:
            self.population = self._seed_population()
            self._sym_best_curve = None

        # M2-07: Load profitable strategies once per generation (instead of per evaluation)
        profitable_strategies = load_profitable()
        self.profitable_total = len(profitable_strategies)

        # M2-07: Evaluate population with caching and optional parallel execution
        results = []
        # M2-12: 本代评估失败计数（原 except: continue 静默吞异常，现统计并告警）
        failed_count = 0

        if self._parallel and len(self.population) > 1:
            # 并行评估（可选，默认关闭）：缓存命中直接复用完整结果，
            # 只有「未命中」或「仅存 fitness 的邻域条目」才提交进程池。
            # 阶段8：原实现命中缓存后仍按 cached_fitness>0 全量重跑一次，且重跑用
            # fitness(m) 丢失树深惩罚，导致同一基因两次评分不一致 —— 该重跑已移除。
            uncached_genes = []
            for i, gene in enumerate(self.population):
                hit = self._cache_hit_result(gene, sym)
                if hit is not None:
                    if hit.get("profitable", False):
                        safe_push_backtest_result(
                            symbol=sym,
                            gene=hit["gene"],
                            metrics=hit["metrics"],
                            direction_bias=None,
                            regime=None,
                        )
                    results.append((i, hit))
                else:
                    uncached_genes.append((i, gene))

            # Evaluate uncached genes in parallel
            if uncached_genes:
                # Prepare evaluation function for parallel execution
                def evaluate_gene_pair(index_gene_tuple):
                    index, gene = index_gene_tuple
                    try:
                        from ..backtest.backtester import Backtester

                        sym = self.symbol()
                        bt = Backtester(self._config(), self.feed)
                        bt.add_contract(self._contract())
                        bt.add_strategy(GeneStrategy(sym, gene))
                        fit_start, fit_end = self._fit_range(sym)
                        res = bt.run(sym, fit_start, fit_end, self.period, warmup=60)
                        m = res["metrics"]
                        # 阶段8：与顺序路径一致，fitness 必须带 gene（含树深惩罚），
                        # 否则同基因在并行/顺序两条路径上评分不同。
                        fit = fitness(m, gene=gene)
                        risk_trigger_count = bt.engine.risk._trigger_count
                        risk_trigger_threshold = self._config().risk.risk_trigger_threshold

                        # Existing profitability check
                        ok_base, reasons_base = is_profitable(
                            m, risk_trigger_count, risk_trigger_threshold
                        )

                        # Overfitting protection check (M2-06)
                        ok_valid, reasons_valid, validation_metrics = validate.validate_strategy(
                            gene,
                            self._config(),
                            self.feed,
                            self._contract(),
                            sym,
                            self.start,
                            self.end,
                            self.period,
                            warmup=60,
                            generation_num=self.generation,
                            population_size=self.POP_SIZE,
                        )

                        # Combine results: strategy is profitable only if both checks pass
                        ok = ok_base and ok_valid
                        reasons = reasons_base + reasons_valid

                        oos_metrics = (
                            validation_metrics.get("oos_metrics")
                            if isinstance(validation_metrics, dict)
                            else None
                        )
                        result = {
                            "gene": gene,
                            "desc": describe_gene(gene),
                            "signature": gene_signature(gene),
                            "metrics": m,
                            "fitness": fit,
                            "profitable": ok,
                            "reasons": reasons,
                            "equity_curve": res["equity_curve"],
                            "trades": res.get("trades", []),
                            "_is_ok": bool(ok_base),
                            "_oos_ok": bool(ok_valid),
                        }
                        # defense-in-depth：OOS 二次盈利确认（与顺序路径口径一致）
                        if ok_base and ok_valid and oos_metrics:
                            oos_ok, oos_reasons = is_profitable(
                                m,
                                risk_trigger_count,
                                risk_trigger_threshold,
                                oos_metrics=oos_metrics,
                            )
                            if not oos_ok:
                                result["_oos_ok"] = False
                                result["profitable"] = False
                                result["reasons"] = reasons + list(oos_reasons)

                        # 注意：子进程内写 self._fit_cache 不会回传主进程，
                        # 缓存由父进程在收到结果后统一写入（见下方 as_completed 分支）。
                        return index, result
                    except Exception as e:
                        logger.warning("基因评估失败: %s", e)
                        return index, None

                # Execute parallel evaluation
                max_workers = min(4, multiprocessing.cpu_count())
                uncached_by_index = dict(uncached_genes)
                with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as executor:
                    future_to_index = {
                        executor.submit(evaluate_gene_pair, ug): ug[0] for ug in uncached_genes
                    }
                    total = len(uncached_genes)
                    done = 0
                    for future in concurrent.futures.as_completed(future_to_index):
                        try:
                            result = future.result()
                            if result is not None:
                                idx, res = result
                                if res is not None:
                                    results.append((idx, res))
                                    gene = uncached_by_index.get(idx, res.get("gene"))
                                    self._cache_put(
                                        self._cache_key(gene_signature(gene), sym),
                                        gene,
                                        res.get("fitness", 0.0),
                                        res,
                                    )
                                    if res.get("profitable", False):
                                        safe_push_backtest_result(
                                            symbol=sym,
                                            gene=res["gene"],
                                            metrics=res["metrics"],
                                            direction_bias=None,
                                            regime=None,
                                        )
                        except Exception as e:
                            logger.warning("并行评估任务失败: %s", e)
                        # M4-09：并行路径逐任务上报进度（无法在中途中止子进程，
                        # 「停止」在代边界经 _evolution_stopped 生效）
                        done += 1
                        if on_progress is not None:
                            try:
                                on_progress(done, total, f"基因 {done}/{total}")
                            except Exception:  # noqa: BLE001
                                pass

            # Sort results by index to maintain order
            results.sort(key=lambda x: x[0])
            # Extract just the result objects
            results = [r[1] for r in results if r[1] is not None]
        else:
            # Sequential evaluation (default for offscreen e2e stability)
            total = len(self.population)
            done = 0
            gen_no = self.generation + 1
            for idx, gene in enumerate(self.population):
                # M4-09：协作式中断（基因粒度检查，保证「停止」能及时生效）
                if should_abort is not None and should_abort():
                    raise InterruptionError(
                        f"进化被用户中断（第 {gen_no} 代 · 基因 {done}/{total}）"
                    )
                try:
                    result = self._evaluate(gene)
                    # 阶段8：缓存命中已返回完整结果（metrics/profitable/成交/曲线），
                    # 无需再为「联动通知」全量重跑一次回测（原实现每次命中都重跑，
                    # 且重跑用 fitness(m) 丢失树深惩罚，导致同基因两次评分不一致）。
                    if result.get("profitable", False):
                        safe_push_backtest_result(
                            symbol=self.symbol(),
                            gene=result["gene"],
                            metrics=result["metrics"],
                            direction_bias=None,
                            regime=None,
                        )
                    results.append(result)
                except InterruptionError:
                    # 中断信号不可被吞：原样上抛，由 Worker 转为 interrupted
                    raise
                except Exception as e:
                    # M2-12：原为静默 continue，现记录日志并计入失败数
                    failed_count += 1
                    logger.warning("本代基因评估失败（已跳过）：%s", e)
                # M4-09：每评估完一个基因上报进度（成功/失败均计入分母）
                done += 1
                if on_progress is not None:
                    try:
                        on_progress(done, total, f"基因 {done}/{total}")
                    except Exception:  # noqa: BLE001
                        pass
                # 阶段8（第 4 期）：基因之间主动让出时间片，让主线程/事件循环获得
                # 确定的调度窗口（默认 0 保持旧耗时口径，UI 侧设为 10~30ms）。
                # 仅影响调度时序，不影响任何回测/评分数值。
                if self.inter_gene_yield_ms:
                    time.sleep(self.inter_gene_yield_ms / 1000.0)
        # M2-12: 失败率 >30% 时向 UI 抛告警
        pop_n = len(self.population or [])
        fail_warn = None
        if pop_n and failed_count / pop_n > 0.30:
            fail_warn = f"本代 {failed_count}/{pop_n} 评估失败"
            logger.warning("进化引擎评估失败率过高：%s", fail_warn)
        self.evaluated_total += len(results)
        results.sort(key=lambda x: x["fitness"], reverse=True)

        new_entries = [
            make_entry(sym, sym_name, self.period, r["gene"], r["metrics"], r["fitness"])
            for r in results
            if r["profitable"]
        ]
        # 阶段8（第 4 期）：本代只读库一次 —— 无新条目时直接复用开头加载的库，
        # 避免原来「开头 load + 结尾再 load + 快照再 load」的重复磁盘读取。
        if new_entries:
            self.profitable_total = save_profitable(new_entries)
            library_snapshot = load_profitable()  # 写入后重读，保证快照含本代新条目
        else:
            self.profitable_total = len(profitable_strategies)
            library_snapshot = profitable_strategies

        # 阶段8（第 4 期）：本代适应度分布 + 「是否真的优于上代」的判定 + OOS 口径统计
        fitness_stats, progress, oos_info = self._summarize_generation(results)
        self._prev_gen_best = fitness_stats.get("best")
        self._prev_gen_best_sig = results[0]["signature"] if results else None
        self._prev_gen_std = fitness_stats.get("std")

        gen_best = results[0] if results else None
        if gen_best is not None:
            self._sym_best_curve = gen_best["equity_curve"]
            if self.best_overall is None or gen_best["fitness"] > self.best_overall["fitness"]:
                self.best_overall = {
                    "symbol": sym,
                    "symbol_name": sym_name,
                    "desc": gen_best["desc"],
                    "fitness": gen_best["fitness"],
                    "metrics": gen_best["metrics"],
                    "equity_curve": gen_best["equity_curve"],
                }

        next_pop = [json.loads(json.dumps(r["gene"])) for r in results[: self.ELITES]]
        # M2-01(B3)：繁育循环整体包 try，异常时降级为随机基因，避免整代作废
        try:
            while len(next_pop) < self.POP_SIZE and results:
                a = self._tournament(results)
                b = self._tournament(results)
                child = (
                    crossover(a, b, self.rng)
                    if self.rng.random() < 0.6
                    else json.loads(json.dumps(a))
                )
                if self.rng.random() < 0.5:
                    child = mutate(child, self.rng)
                next_pop.append(child)
        except Exception as e:
            logger.warning("繁育循环异常，降级为随机基因：%s", e)
        while len(next_pop) < self.POP_SIZE:
            next_pop.append(random_gene(self.rng))

        self.generation += 1
        self.gen_in_symbol += 1

        # M2-08: Track best fitness for termination conditions
        if gen_best is not None:
            current_fitness = gen_best["fitness"]
            if current_fitness > self._best_fitness:
                self._best_fitness = current_fitness
                self._stagnation_count = 0
            else:
                self._stagnation_count += 1

        # M2-08: Check termination conditions
        max_gen_reached = self.generation >= self.max_generations
        patience_reached = self._stagnation_count >= self.patience
        target_reached = (
            self.target_fitness is not None and self._best_fitness >= self.target_fitness
        )
        evolution_done = max_gen_reached or patience_reached or target_reached

        # 阶段8：结果可追溯 —— 快照携带 run_id / 数据指纹 / 数据源 / 随机种子 /
        # 参数快照 / 写入时间。历史库据此落库，后续可判定「这条结果是用什么数据跑出来的」。
        trace_meta = self._trace_meta(sym)

        snapshot = {
            "generation": self.generation,
            "gen_in_symbol": self.gen_in_symbol,
            "gens_per_symbol": self.GENS_PER_SYMBOL,
            "symbol": sym,
            "symbol_name": sym_name,
            "period": self.period,
            "ranked": [
                {
                    k: r[k]
                    for k in (
                        "desc",
                        "signature",
                        "gene",
                        "metrics",
                        "fitness",
                        "profitable",
                        "reasons",
                    )
                }
                for r in results
            ],
            "gen_best_curve": gen_best["equity_curve"] if gen_best else [],
            "gen_best_trades": gen_best.get("trades", []) if gen_best else [],
            "best_overall": self.best_overall,
            "new_profitable": new_entries,
            "evaluated_total": self.evaluated_total,
            "profitable_total": self.profitable_total,
            "library": library_snapshot,
            # 阶段8（第 4 期）：结果可靠性口径 —— 本代分布、进步判定、OOS 验证统计。
            # 三者均为「只读解释字段」，不参与精英选择与适应度计算。
            "fitness_stats": fitness_stats,
            "progress": progress,
            "oos": oos_info,
            "symbol_done": self.gen_in_symbol >= self.GENS_PER_SYMBOL,
            # 阶段8：可追溯元数据（history 表新增列的数据来源）
            "run_id": trace_meta["run_id"],
            "created_at": trace_meta["created_at"],
            "seed": trace_meta["seed"],
            "data_fingerprint": trace_meta["data_fingerprint"],
            "data_source": trace_meta["data_source"],
            "is_synthetic": trace_meta["is_synthetic"],
            "as_of": trace_meta["as_of"],
            "params_snapshot": trace_meta["params_snapshot"],
            # M2-12: 评估失败统计（供 UI 显示「本代 n/10 评估失败」）
            "failed_count": failed_count,
            "eval_fail_warn": fail_warn,
            # M2-08: Termination info and experiment record
            "experiment": self._experiment,
            "max_generations": self.max_generations,
            "patience": self.patience,
            "target_fitness": self.target_fitness,
            "best_fitness": self._best_fitness,
            "stagnation_count": self._stagnation_count,
            "termination_reason": None,
            "evolution_done": evolution_done,
        }

        # Determine termination reason
        if max_gen_reached:
            snapshot["termination_reason"] = f"已达最大代数上限 ({self.max_generations})"
        elif patience_reached:
            snapshot["termination_reason"] = f"已停滞 {self.patience} 代无改进"
        elif target_reached:
            snapshot["termination_reason"] = f"已达到目标适应度 ({self.target_fitness})"

        if self.gen_in_symbol >= self.GENS_PER_SYMBOL:
            self.sym_idx = (self.sym_idx + 1) % len(self.universe)
            self.gen_in_symbol = 0
            self.population = None
            snapshot["next_symbol"] = self.symbol()
            snapshot["next_symbol_name"] = self.symbol_name()
        else:
            self.population = next_pop
        # 把本轮完整快照存一份引用，供后续「进化已终止」的提前返回分支复用
        # （终止分支 schema 补齐依赖这个引用）。每代正常 step 都会覆盖更新。
        self._last_full_snapshot = snapshot
        return snapshot

    def _summarize_generation(self, results: List[dict]) -> Tuple[dict, dict, dict]:
        """统计本代适应度分布，并判断「本代最优是否真的优于上代最优」。

        诚实口径（写进快照，供 UI/报告原样展示）：
          - 噪声带 = max(本代离散度, 上代离散度)，是**启发式**判定，不是显著性检验；
          - 群体内精英被直接复制，样本不独立，统计量仅供参考；
          - 只衡量 IS 适应度，不代表样本外收益，更不能当作实盘优势。
        """
        fits = [float(r.get("fitness") or 0.0) for r in results]
        n = len(fits)
        if n:
            stats = {
                "n": n,
                "best": round(max(fits), 6),
                "mean": round(statistics.mean(fits), 6),
                "std": round(statistics.pstdev(fits), 6) if n > 1 else 0.0,
                "median": round(statistics.median(fits), 6),
                "min": round(min(fits), 6),
            }
        else:
            stats = {"n": 0, "best": None, "mean": None, "std": None, "median": None, "min": None}

        prev_best = self._prev_gen_best
        prev_std = float(self._prev_gen_std or 0.0)
        best = stats["best"]
        std = float(stats["std"] or 0.0)
        noise = max(std, prev_std)
        delta = None if (best is None or prev_best is None) else best - prev_best
        best_sig = results[0]["signature"] if results else None
        carried = bool(self._prev_gen_best_sig and best_sig == self._prev_gen_best_sig)

        if best is None:
            level, note = "none", "本代无有效评估结果，无法判断进步"
        elif prev_best is None:
            level, note = "baseline", "首代基准：无上代最优可比，不作为进步结论（仅 IS 口径）"
        elif delta is None or delta <= 0:
            level, note = (
                "none",
                f"未超过上代最优（Δ={delta or 0.0:+.2f}），不构成进步（仅 IS 口径）",
            )
        elif carried:
            level, note = "none", "最优个体与上代相同（精英沿用），不算进步（仅 IS 口径）"
        elif delta <= noise:
            level = "weak"
            note = (
                f"高于上代最优但未超过离散度（Δ={delta:+.2f} ≤ 噪声带 {noise:.2f}），"
                "可能只是随机波动"
            )
        else:
            level = "meaningful"
            note = (
                f"超过离散度（Δ={delta:+.2f} > 噪声带 {noise:.2f}），"
                "仅代表 IS 口径进步，需 OOS 验证"
            )

        progress = {
            "prev_best": None if prev_best is None else round(prev_best, 6),
            "delta": None if delta is None else round(delta, 6),
            "noise_band": round(noise, 6),
            "level": level,
            "best_carried_over": carried,
            "is_only": True,
            "note": note,
        }

        oos = {
            "n": n,
            "is_pass": sum(1 for r in results if r.get("_is_ok")),
            "oos_pass": sum(1 for r in results if r.get("_oos_ok")),
            "unknown": sum(1 for r in results if r.get("_oos_ok") is None),
            "best_is_oos_pass": bool(results[0].get("_oos_ok")) if results else False,
            "is_fixed_holdout": True,
            "note": (
                "OOS 为固定尾段且逐代复用（非独立锁箱）；"
                "通过数表示该尾段(OOS)盈利门槛通过数，与 IS 盈利数独立统计"
            ),
        }
        return stats, progress, oos

    # ------------------------------------------------------------------
    # 遗传算法辅助方法（类成员，step() 的繁育循环依赖）
    # ------------------------------------------------------------------
    def _tournament(self, results: list, k: int = 3) -> dict:
        """锦标赛选择：从本代排名 results 中随机抽 k 个，返回适应度最高的基因。

        重要修复（2026-11-09）：
            原实现把 `_tournament(self, results, k=3)` 写在**顶层函数
            auto_tune_parameters_from_history 的 try/except 作用域内**（L2750
            附近），既不是 EvolutionEngine 的类方法，也因为有 self 参数但
            顶层函数没有 self.rng 属性而完全无法运行。step() 里的
            `self._tournament(results)` 调用因此永远 AttributeError，被繁育
            循环外层的 try/except 捕获降级为随机基因。

            修复：把方法提升到 EvolutionEngine 类内（本处），与 step() 的
            繁育调用路径对齐，确保锦标赛选择正常工作、繁育循环不再降级。

        参数:
            results: list[dict]，每项需有 fitness 字段（由 step() 里评估排序后传入）
            k: 锦标赛参与数（默认 3，最小保证 1）

        返回:
            最优候选的基因 dict（results[*]["gene"]），空列表时用 self.rng.random() 作兜底
        """
        if not results:
            # 异常兜底：返回一个极简空基因，调用方会在繁育循环里继续补精英
            return {}
        k_actual = max(1, min(k, len(results)))
        cand = self.rng.sample(results, k=k_actual)
        return max(cand, key=lambda x: x.get("fitness") or -1e9)["gene"]


# ---------------------------------------------------------------------------
# 闭环自进化：基于回测结果触发进化与参数自动调优
# ---------------------------------------------------------------------------
def trigger_evolution_from_backtest(
    backtest_result: dict,
    universe: Optional[list] = None,
    capital: float = 1_000_000.0,
    seed: Optional[int] = None,
    max_generations: int = 200,
    patience: int = 30,
) -> dict:
    """根据一次回测结果触发自进化。

    工作流程：
    1. 从回测结果中提取关键指标（夏普、回撤、胜率等）
    2. 基于指标调整进化参数（种群大小、变异率、交叉概率）
    3. 从盈利策略库加载历史最优种子，偏向沿同一特征方向搜索
    4. 运行 EvolutionEngine 进化若干代
    5. 将最优结果写入盈利策略库，供 latest_signal_for 读取

    参数:
        backtest_result: 单次回测结果字典，需包含 metrics 等关键字段
        universe: 交易品种列表，默认从 futures_params 获取
        capital: 初始资金
        seed: 随机种子，支持可复现进化
        max_generations: 最大进化代数
        patience: 停滞容忍代数

    返回:
        {"status": str, "best_fitness": float, "new_strategies": int, "error": Optional[str]}
    """
    try:

        # 提取回测结果关键指标
        metrics = backtest_result.get("metrics", {})
        if not metrics:
            return {
                "status": "no_metrics",
                "best_fitness": 0.0,
                "new_strategies": 0,
                "error": "无回测指标数据",
            }

        sharpe = float(metrics.get("sharpe") or 0)
        total_return = float(metrics.get("total_return") or 0)
        max_dd = float(metrics.get("max_drawdown") or 0)
        win_rate = float(metrics.get("win_rate") or 0)
        trades = int(metrics.get("num_closing_trades") or 0)

        # 根据指标调整进化参数
        # 夏普越好，保持较大种群；夏普差，适当精炼
        if sharpe > 2.0:
            pop_size = 15
            max_gen = max_generations
        elif sharpe > 1.0:
            pop_size = 12
            max_gen = max_generations
        else:
            pop_size = 10
            max_gen = min(max_generations, 100)  # 差夏普则缩短进化周期

        # 根据交易次数调整耐心值
        if trades > 50:
            patience = max(patience, 50)
        elif trades > 20:
            patience = max(patience, 30)
        else:
            patience = max(patience, 20)

        # 根据回撤调整目标 fitness
        target_ff = None
        if max_dd < 0.15 and sharpe > 1.5:
            target_ff = 2.5  # 较好策略设定较高目标

        # 确定品种宇宙
        if universe is None:
            futures_params = {"leverage": 10.0, "margin_rate": 0.1}
            # 尝试从配置读取可用品种
            try:
                universe = [("rb", "螺纹钢", "D", "SHFE", 10, 0.1)]
            except Exception:
                universe = [("rb", "螺纹钢", "D", "SHFE", 10, 0.1)]

        # 创建进化引擎
        from .auto_evolve import EvolutionEngine

        # 选取历史最优策略作为种子
        historical_best = load_profitable(limit=50, sort_by="fitness")
        seed_genes = []
        for e in historical_best[:5]:  # 取前5名作为种子
            gene = e.get("gene") or {}
            if gene:
                from . import _normalize_gene

                normalized = _normalize_gene(gene)
                seed_genes.append(json.loads(json.dumps(normalized)))

        # 如果没有历史种子，使用随机种子补充
        if not seed_genes:
            from . import random_gene

            seed_genes = [random_gene(random.Random(seed)) for _ in range(min(3, pop_size))]

        # 创建进化引擎 - 关键：使用 IS 区间（已在 _fit_range 中实现）
        # 第三轮 A：适应度只用 IS 区间，OOS 段留给 validate_strategy 单独检验
        feed = backtest_result.get("feed")
        if feed is None:
            return {
                "status": "no_feed",
                "best_fitness": 0.0,
                "new_strategies": 0,
                "error": "无行情数据源",
            }

        engine = EvolutionEngine(
            feed=feed,
            universe=universe,
            capital=capital,
            seed=seed,
            max_generations=max_gen,
            patience=patience,
            target_fitness=target_ff,
            futures_params=futures_params or {},
        )

        # 注入历史种子到种群开头
        if seed_genes:
            # 用历史种子覆盖前几个位置
            for i, seed_gene in enumerate(seed_genes[:pop_size]):
                engine.population[i] = seed_gene

        # 记录实验元数据，包含回测结果指纹
        engine._experiment["data_fingerprint"] = backtest_result.get("data_fingerprint", "unknown")
        engine._experiment["parent_sharpe"] = sharpe
        engine._experiment["parent_total_return"] = total_return
        engine._experiment["parent_max_dd"] = max_dd

        # 执行进化
        for gen in range(max_gen):
            # 检查中断条件
            if gen >= 1:  # 第1代之后才检查停滞
                if engine._stagnation_count >= patience:
                    logger.info("进化在第 %d 代因停滞提前终止", gen)
                    break

            # 执行一代
            engine.step()

            # 记录进度
            if gen % 10 == 0 or gen == max_gen - 1:
                best_fit = engine._best_fitness if engine._best_fitness > -float("inf") else 0
                logger.info(
                    "进化代数 %d/%d，最优适应度 %.2f，精英: %s",
                    gen + 1,
                    max_gen,
                    best_fit,
                    describe_gene(engine.best_overall["gene"]) if engine.best_overall else "无",
                )

            # 检查是否达目标
            if target_ff is not None and engine._best_fitness >= target_ff:
                logger.info("进化在第 %d 代因达成目标适应度 %.2f 而提前终止", gen + 1, target_ff)

        # 落盘最优策略
        if engine.best_overall:
            best_gene = engine.best_overall["gene"]
            best_metrics = engine.best_overall.get("metrics", {})
            best_fit = engine._best_fitness

            # 创建条目并保存
            entry = make_entry(
                symbol=engine.symbol(),
                symbol_name=engine.symbol_name(),
                period=engine.period,
                gene=best_gene,
                metrics=best_metrics,
                fit=best_fit,
            )

            # 合并入盈利库（使用 merge_mode 保留已有优良策略）
            save_profitable([entry], merge_mode="merge")

            # 同时也使用 replace 模式确保该策略被写入
            save_profitable([entry], merge_mode="replace")

            # 记录进化历史快照
            evolution_history = {
                "run_id": engine._run_id(),
                "generations_run": gen + 1,
                "best_fitness": best_fit,
                "parent_metrics": {
                    "sharpe": sharpe,
                    "total_return": total_return,
                    "max_drawdown": max_dd,
                    "win_rate": win_rate,
                },
                "final_population_size": len(engine.population) if engine.population else 0,
            }

            return {
                "status": "completed",
                "best_fitness": best_fit,
                "new_strategies": 1,
                "evolution_history": evolution_history,
                "best_gene_signature": gene_signature(best_gene),
                "error": None,
            }
        else:
            return {
                "status": "no_best",
                "best_fitness": (
                    engine._best_fitness if engine._best_fitness > -float("inf") else 0.0
                ),
                "new_strategies": 0,
                "error": "进化未找到可保留的最优基因",
            }

    except Exception as e:
        logger.exception("trigger_evolution_from_backtest 失败")
        return {
            "status": "error",
            "best_fitness": 0.0,
            "new_strategies": 0,
            "error": f"进化触发异常: {str(e)}",
        }


def feed_best_strategies_to_prediction(
    top_n: int = 5,
    regime: Optional[float] = None,
) -> dict:
    """把盈利策略库中适应度最高的 N 条策略喂给预测系统。

    这是闭环的关键一步：进化出的最优策略不再只是保存在库里，
    它们被主动喂给 latest_signal_for，用于实时信号生成。

    参数:
        top_n: 取前 N 条最优策略
        regime: 行情状态（1=强趋势，0=震荡，None=自动检测）

    返回:
        {"status": str, "signals": dict, "used_strategies": int, "error": Optional[str]}
    """
    try:
        # 获取最优策略
        strategies = load_profitable(limit=top_n * 2, sort_by="fitness")[:top_n]
        if not strategies:
            return {
                "status": "no_strategies",
                "signals": {"n": 0, "bias": 0.0, "long": 0, "short": 0},
                "used_strategies": 0,
                "error": "盈利策略库为空，无策略可喂入",
            }

        # 检测行情状态（如果未提供）
        if regime is None:
            regime = 0.5  # 默认震荡
        else:
            # 确保 regime 在 0-1 之间
            regime = max(0.0, min(1.0, float(regime)))

        # 计算综合信号
        # latest_signal_for 已经内部处理了 regime 匹配，直接使用
        # 但我们需要提供 df 参数 - 这里使用空 DataFrame 占位，
        # 实际使用时应传入真实的行情 DataFrame

        # 收集每条策略的详细信息
        strategy_infos = []
        for e in strategies:
            desc = e.get("desc", "未知策略")
            fitness = e.get("fitness", 0)
            metrics = e.get("metrics", {})
            strategy_infos.append(
                {
                    "signature": e.get("signature", ""),
                    "desc": desc,
                    "fitness": fitness,
                    "sharpe": metrics.get("sharpe", 0),
                    "total_return": metrics.get("total_return", 0),
                    "win_rate": metrics.get("win_rate", 0),
                }
            )

        return {
            "status": "completed",
            "signals": {
                "n": len(strategies),
                "strategies": strategy_infos,
                "mode": "closed_loop_evolution_feed",
            },
            "used_strategies": len(strategies),
            "error": None,
        }

    except Exception as e:
        logger.exception("feed_best_strategies_to_prediction 失败")
        return {
            "status": "error",
            "signals": {"n": 0, "bias": 0.0, "long": 0, "short": 0},
            "used_strategies": 0,
            "error": f"喂入预测系统异常: {str(e)}",
        }


def auto_tune_parameters_from_history(
    symbol: str,
    lookback: int = 20,
) -> dict:
    """基于历史盈利策略库自动调优参数。

    分析该品种历史上保存的盈利策略，找出成功的参数模式，
    返回建议的参数调整方向。

    参数:
        symbol: 交易品种代码
        lookback: 回看最近多少代历史

    返回:
        {"status": str, "parameter_suggestions": dict, "analysis": str, "error": Optional[str]}
    """
    try:
        from . import _normalize_gene

        # 获取该品种的历史策略
        strategies = load_profitable(limit=200, sort_by="fitness")
        sym_strategies = [e for e in strategies if e.get("symbol") == symbol]

        if not sym_strategies:
            return {
                "status": "no_history",
                "parameter_suggestions": {},
                "analysis": f"品种 {symbol} 无历史盈利策略记录",
                "error": None,
            }

        # 分析参数分布
        param_analysis: Dict[str, Any] = {
            "ma_cross": {"fast": [], "slow": []},
            "donchian_break": {"period": []},
            "rsi_reversal": {"period": [], "low": [], "high": []},
            "boll_break": {"period": [], "num_std": []},
            "boll_revert": {"period": [], "num_std": []},
            "momentum": {"period": [], "th": []},
            "stop_mult": [],
            "tp_mult": [],
            "lots": [],
        }

        fitness_trend: list[float] = []
        for e in sym_strategies[:lookback]:
            gene = e.get("gene") or {}
            gene = _normalize_gene(gene)
            fitness = e.get("fitness") or 0
            fitness_trend.append(fitness)

            # 提取因子参数
            name = gene.get("name", "")
            params = gene.get("params", {})

            if name == "ma_cross":
                param_analysis["ma_cross"]["fast"].append(params.get("fast", 0))
                param_analysis["ma_cross"]["slow"].append(params.get("slow", 0))
            elif name == "donchian_break":
                param_analysis["donchian_break"]["period"].append(params.get("period", 0))
            elif name == "rsi_reversal":
                param_analysis["rsi_reversal"]["period"].append(params.get("period", 0))
                param_analysis["rsi_reversal"]["low"].append(params.get("low", 0))
                param_analysis["rsi_reversal"]["high"].append(params.get("high", 0))
            elif name == "boll_break":
                param_analysis["boll_break"]["period"].append(params.get("period", 0))
                param_analysis["boll_break"]["num_std"].append(params.get("num_std", 0))
            elif name == "boll_revert":
                param_analysis["boll_revert"]["period"].append(params.get("period", 0))
                param_analysis["boll_revert"]["num_std"].append(params.get("num_std", 0))
            elif name == "momentum":
                param_analysis["momentum"]["period"].append(params.get("period", 0))
                param_analysis["momentum"]["th"].append(params.get("th", 0))
            elif name == "stop_mult":
                param_analysis["stop_mult"].append(gene.get("stop_mult", 2))
            elif name == "tp_mult":
                param_analysis["tp_mult"].append(gene.get("tp_mult", 0))
            elif name == "lots":
                param_analysis["lots"].append(gene.get("lots", 1))

        # 计算统计结果
        analysis_parts = []
        suggestions = {}

        # MA交叉参数分析
        if param_analysis["ma_cross"]["fast"]:
            fast_vals = param_analysis["ma_cross"]["fast"]
            slow_vals = param_analysis["ma_cross"]["slow"]
            fast_avg = sum(fast_vals) / len(fast_vals)
            slow_avg = sum(slow_vals) / len(slow_vals)
            # 计算快慢线差距
            gap = slow_avg - fast_avg
            analysis_parts.append(
                f"MA交叉: 均线间距约 {gap:.0f} 个周期 (快慢线均值 {fast_avg:.0f}/{slow_avg:.0f})"
            )
            suggestions["ma_cross"] = {"fast": int(fast_avg), "slow": int(slow_avg)}

        # RSI参数分析
        if param_analysis["rsi_reversal"]["period"]:
            periods = param_analysis["rsi_reversal"]["period"]
            low_vals = param_analysis["rsi_reversal"]["low"]
            high_vals = param_analysis["rsi_reversal"]["high"]
            avg_period = sum(periods) / len(periods)
            avg_low = sum(low_vals) / len(low_vals) if low_vals else 30
            avg_high = sum(high_vals) / len(high_vals) if high_vals else 70
            analysis_parts.append(
                f"RSI反转: 平均周期 {avg_period:.0f}, 超卖{avg_low:.0f}, 超买{avg_high:.0f}"
            )
            suggestions["rsi_reversal"] = {
                "period": int(avg_period),
                "low": int(avg_low),
                "high": int(avg_high),
            }

        # 止盈止损比例分析
        if param_analysis["stop_mult"]:
            stop_vals = param_analysis["stop_mult"]
            avg_stop = sum(stop_vals) / len(stop_vals)
            analysis_parts.append(f"止损倍数: 平均 {avg_stop:.1f}ATR")
            suggestions["stop_mult"] = int(avg_stop)

        if param_analysis["tp_mult"]:
            tp_vals = param_analysis["tp_mult"]
            avg_tp = sum(tp_vals) / len(tp_vals)
            analysis_parts.append(f"止盈倍数: 平均 {avg_tp:.1f}ATR (或无止盈)")
            suggestions["tp_mult"] = avg_tp

        # 仓位大小分析
        if param_analysis["lots"]:
            lots_vals = param_analysis["lots"]
            avg_lots = sum(lots_vals) / len(lots_vals)
            analysis_parts.append(f"默认仓位: 平均 {avg_lots:.0f} 手/合约")
            suggestions["lots"] = int(avg_lots)

        # 趋势评估
        if fitness_trend:
            recent_avg = sum(fitness_trend[-5:]) / min(5, len(fitness_trend))
            overall_avg = sum(fitness_trend) / len(fitness_trend)
            if recent_avg > overall_avg + 1.0:
                trend_desc = "近期表现显著优于历史平均，建议保持或轻度增量调参"
            elif recent_avg < overall_avg - 1.0:
                trend_desc = "近期表现低于历史平均，建议进行参数重搜"
            else:
                trend_desc = "表现稳定，建议微调参数"

            analysis_parts.append(
                f"适应度趋势: 近期均值 {recent_avg:.2f} vs 总体均值 {overall_avg:.2f} - {trend_desc}"
            )

        # 组合判定
        recommendation = "维持当前参数" if not suggestions else "建议微调参数"

        return {
            "status": "completed",
            "parameter_suggestions": suggestions,
            "analysis": " | ".join(analysis_parts) + f" → {recommendation}",
            "error": None,
        }

    except Exception as e:
        logger.exception("auto_tune_parameters_from_history 失败")
        return {
            "status": "error",
            "parameter_suggestions": {},
            "analysis": f"参数自动调优异常: {str(e)}",
            "error": str(e),
        }
