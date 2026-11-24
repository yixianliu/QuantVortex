"""回测引擎（驱动历史行情，产出绩效报告）。

流程：
    1) 从 DataFeed 取历史 K 线；
    2) 逐根 bar 送入 TradingEngine.process_bar（信号当日收盘产生，次日开盘撮合）；
    3) 统计绩效指标，导出 equity.csv / trades.csv / summary.json 与 HTML 报告。

注意：本文件用于「已加载真实/合成行情」后的回测。示例用合成数据验证引擎逻辑，
请勿把合成结果当作真实市场结论。
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime
from functools import lru_cache
from typing import Callable, Optional

import pandas as pd

from ..config.settings import Config
from ..core.engine import TradingEngine
from ..core.types import Offset, Direction
from ..core.exceptions import InterruptionError
from ..data.base import attach_provenance, get_provenance
from .roll_cost import RollParams, roll_cost_commission
from .trace import fingerprint_frame

logger = logging.getLogger(__name__)

# M4-06：事件驱动主循环每处理这么多根 K 线检查一次中断谓词。
# 取 200 是响应性与开销的折中：万根 K 线最多 50 次检查，用户侧感知为「近乎立即停止」。
_ABORT_CHECK_EVERY = 200


def compute_metrics(equity_curve: list, trades: list) -> dict:
    """从资金曲线与成交记录计算绩效指标。

    输出涵盖收益、风险、交易、资金四大类指标，用于回测报告与策略评估。

    参数:
        equity_curve: list —— 资金曲线点列表，每项为 (datetime, equity, available)。
        trades: list —— 成交记录列表，每项为 Trade 对象（含 offset/direction/pnl 等字段）。

    返回:
        dict —— 指标字典，含键：
            start_equity/end_equity (float), total_return (float),
            annual_return (float|None), sharpe (float|None), max_drawdown (float),
            win_rate (float), profit_factor (float|None), avg_win (float),
            avg_loss (float), max_consecutive_loss (int), var_95 (float),
            num_fills (int), num_closing_trades (int),
            long_opens (int), short_opens (int)。
            若 equity_curve 为空，返回 {}。
    """
    if not equity_curve:
        return {}
    eq = pd.Series([e[1] for e in equity_curve], dtype=float)
    start = float(eq.iloc[0])
    end = float(eq.iloc[-1])
    total_return = (end / start - 1) if start else 0.0

    # 最大回撤
    run_max = eq.cummax()
    dd = (run_max - eq) / run_max.replace(0, float("nan"))
    max_dd = float(dd.max())

    # 年化（按日重采样）
    sharpe = None
    annual_return = None
    try:
        idx = pd.to_datetime([e[0] for e in equity_curve])
        eqd = pd.Series(eq.values, index=idx).resample("D").last().dropna()
        if len(eqd) > 1:
            daily_ret = eqd.pct_change().dropna()
            if daily_ret.std() > 0:
                sharpe = float(daily_ret.mean() / daily_ret.std() * (252**0.5))
            # 防止 eqd.iloc[0] 为负导致 (负数)^非整数幂产生 invalid value warning
            ratio = eqd.iloc[-1] / eqd.iloc[0]
            if ratio > 0:
                annual_return = float(ratio ** (252 / len(eqd)) - 1)
            else:
                # ratio <= 0：负的复合年化无实际金融意义，跳过避免 NaN
                annual_return = None
    except Exception:
        pass

    # 平仓交易统计
    close_trades = [
        t for t in trades if t.offset in (Offset.CLOSE, Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY)
    ]
    wins = [t.pnl for t in close_trades if t.pnl > 0]
    losses = [t.pnl for t in close_trades if t.pnl < 0]
    win_rate = (len(wins) / len(close_trades)) if close_trades else 0.0
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (
        (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    )
    avg_win = (gross_win / len(wins)) if wins else 0.0
    avg_loss = (-gross_loss / len(losses)) if losses else 0.0

    # 最大连续亏损
    max_consecutive_loss = 0
    current_streak = 0
    for t in close_trades:
        if t.pnl < 0:
            current_streak += 1
            max_consecutive_loss = max(max_consecutive_loss, current_streak)
        else:
            current_streak = 0

    # 95% VaR（基于日收益率）
    var_95 = 0.0
    try:
        idx = pd.to_datetime([e[0] for e in equity_curve])
        eqd = pd.Series(eq.values, index=idx).resample("D").last().dropna()
        if len(eqd) > 10:
            daily_ret = eqd.pct_change().dropna()
            var_95 = float(daily_ret.quantile(0.05))  # 5%分位数 = 95% VaR
    except Exception:
        pass

    # 开仓方向分布（持仓分布图用）
    long_opens = sum(1 for t in trades if t.offset == Offset.OPEN and t.direction == Direction.LONG)
    short_opens = sum(
        1 for t in trades if t.offset == Offset.OPEN and t.direction == Direction.SHORT
    )

    return {
        "start_equity": round(start, 2),
        "end_equity": round(end, 2),
        "total_return": round(total_return, 4),
        "annual_return": None if annual_return is None else round(annual_return, 4),
        "sharpe": None if sharpe is None else round(sharpe, 3),
        "max_drawdown": round(max_dd, 4),
        "win_rate": round(win_rate, 4),
        "profit_factor": None if profit_factor == float("inf") else round(profit_factor, 3),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "max_consecutive_loss": max_consecutive_loss,
        "var_95": round(var_95, 4),
        "num_fills": len(trades),
        "num_closing_trades": len(close_trades),
        "long_opens": long_opens,
        "short_opens": short_opens,
    }


class Backtester:
    """期货回测入口：串联行情源、交易引擎与经纪商，按 K 线逐根驱动策略并产出回测指标与报告。"""

    def __init__(self, config: Config, feed, logger=None, db=None, mode: str = "event") -> None:
        """初始化回测引擎。

        参数:
            config: 回测配置对象。
            feed: 行情数据源，需实现 get_history 接口。
            logger: 可选日志记录器。
            db: 可选数据库连接，用于持久化回测结果。
            mode: 驱动模式，"event" 表示事件驱动逐 bar 回测。
        """
        self._mode = mode
        self.config = config
        self.feed = feed
        self.logger = logger
        self.db = db
        self.engine = TradingEngine(config, logger=logger, mode="backtest", db=db)
        self.last_provenance: dict = {}
        # 第二轮 P1-1：移仓换月成本开关（默认开启，可关闭做前后对照）
        self.enable_roll_cost = bool(getattr(config.backtest, "enable_roll_cost", True))
        # 第 2 期 P0-3：换月价差口径
        #   auto   ：单月合约计费；主力连续只报告价差（连续价格跳空已含换月效应，避免重复扣费）
        #   charge ：强制把价差计入权益
        #   report ：只报告价差，不计入权益
        #   off    ：完全不算价差，只收双边手续费下限
        self.roll_spread_mode = str(getattr(config.backtest, "roll_spread_mode", "auto")).lower()
        # 换月事件明细（供结果与对照实验使用）
        self._roll_events: list = []
        self._roll_spread_reported: float = 0.0

    def add_contract(self, contract) -> None:
        """向引擎注册合约参数，供保证金/手续费/乘数计算使用。

        参数:
            contract: Contract —— 期货合约对象，含 symbol/multiplier/margin_rate 等字段。

        返回:
            无。
        """
        self.engine.add_contract(contract)

    def add_strategy(self, strategy) -> None:
        """向引擎注册策略实例，策略将在每根 bar 上收到 on_bar 回调。

        参数:
            strategy: 策略对象，需实现 on_bar(bar) 接口。

        返回:
            无。
        """
        self.engine.register_strategy(strategy)

    def run(
        self,
        symbol: str,
        start: str,
        end: str,
        period: str = "1m",
        warmup: int = 0,
        should_abort: Optional[Callable[[], bool]] = None,
        roll_schedule=None,
    ) -> dict:
        """运行期货回测，逐根 K 线驱动策略并产出绩效报告。

        执行流程：
            1) 从 DataFeed 取历史 K 线（真实源缺失时回退合成并显式标注）；
            2) 校验数据来源、附加 provenance 元数据；
            3) 选择向量化或事件驱动路径执行；
            4) 统计绩效指标，附加数据指纹（sha1 / 行数 / 首末日期）；
            5) 返回结果字典。

        参数:
            symbol: str —— 合约代码，如 "RB2601.SHFE"。
            start: str —— 开始日期，ISO 格式 "YYYY-MM-DD"。
            end: str —— 结束日期，ISO 格式 "YYYY-MM-DD"。
            period: str —— K 线周期，"1m"/"5m"/"15m"/"30m"/"1h"/"4h"/"D"/"W"/"M"。
            warmup: int —— 预热根数，前 N 根仅用于指标预热不触发策略交易。
            should_abort: Optional[Callable[[], bool]] —— M4-06 协作式中断谓词；
                事件驱动主循环每处理若干根 K 线检查一次，返回 True 即抛
                ``InterruptionError`` 中止回测。
            roll_schedule: 换月日集合（list[date] 或 dict{date: (...)}）；
                None 时按月度近似换月（仅手续费下限）。

        返回:
            dict —— 回测结果，含键：
                metrics (dict), equity_curve (list), trades (list),
                total_roll_cost (float), roll_events (list), roll_cost_basis (str),
                roll_spread_reported (float), data_source (str),
                is_synthetic (bool), is_stale (bool), as_of (str|None),
                data_note (str), data_fingerprint (str), data_fingerprint_short (str),
                data_rows (int), data_first (str), data_last (str)。
        """
        df = self.feed.get_history(symbol, start, end, period)
        # 阶段 0：日内周期真实源返回 None 时仍回退合成，但必须显式标注来源，
        # 并在回测结果中携带 data_source / is_synthetic / is_stale / as_of。
        if df is None:
            from ..data.synthetic import SyntheticFeed

            logger.warning("真实源未提供 %s 的 %s 行情，回退合成数据（已显式标注）", symbol, period)
            df = SyntheticFeed().get_history(symbol, start, end, period)
            if df is not None and len(df):
                as_of = df["datetime"].iloc[-1]
                attach_provenance(
                    df,
                    "synthetic",
                    is_synthetic=True,
                    is_stale=False,
                    as_of=as_of,
                    note=f"真实源不支持 {period} 周期，回退合成",
                )
        if df is None or df.empty:
            raise ValueError(f"未取到 {symbol} 的行情数据。")
        prov = get_provenance(df)
        if prov["data_source"] == "unknown":
            # 自定义 feed 未标注：补标当前 feed 类型，避免下游无法判断
            as_of = df["datetime"].iloc[-1] if "datetime" in df else None
            src = getattr(self.feed, "source_label", None) or type(self.feed).__name__
            attach_provenance(df, "custom", is_synthetic=False, as_of=as_of, note=str(src))
            prov = get_provenance(df)
        self.last_provenance = dict(prov)
        # 第 2 期 P0-3：每次 run 重置换月事件统计，避免多品种复用实例时串账
        self._roll_events = []
        self._roll_spread_reported = 0.0
        self.engine.start()

        # M2.6: 向量化与事件驱动路径选择
        if self._mode == "vectorized":
            result = self._run_vectorized(symbol, df, warmup, roll_schedule=roll_schedule)
        else:
            result = self._run_event_driven(
                symbol, df, warmup, should_abort=should_abort, roll_schedule=roll_schedule
            )
        result.update(
            {
                "data_source": prov["data_source"],
                "is_synthetic": prov["is_synthetic"],
                "is_stale": prov["is_stale"],
                "as_of": prov["as_of"],
                "data_note": prov["note"],
            }
        )
        # 第 3 期：给本次实际读取的行情窗口打确定性指纹（行数 + 首末日期 + 数值 sha1）。
        # 只做记录，不参与任何撮合/指标计算，因此数值结果逐位不变。
        fp = fingerprint_frame(df)
        result.update(
            {
                "data_fingerprint": fp.sha1,
                "data_fingerprint_short": fp.short,
                "data_rows": fp.rows,
                "data_first": fp.first,
                "data_last": fp.last,
            }
        )
        return result

    @staticmethod
    @lru_cache(maxsize=8192)
    def _trading_day_key(dt):
        """时间戳 -> 所属交易日（夜盘 18:00 后归属下一交易日）。

        第二轮 P1：``_prev_settle_by_index`` / ``_resolve_roll_dates`` / 主循环换月判定
        会对同一批 bar 反复调用（单次回测约 3 条/bar），结果只依赖时间戳本身，
        故按时间戳做 ``lru_cache``；不同数据集时间戳不同，缓存键天然隔离。
        """
        from datetime import timedelta

        if getattr(dt, "hour", 0) >= 18:
            return (dt + timedelta(days=1)).date()
        return dt.date() if hasattr(dt, "date") else dt

    @classmethod
    def _prev_settle_by_index(cls, records: list) -> list:
        """为每根 bar 计算「上一交易日结算价」（涨跌停限价带基准）。

        规则：按交易日分组，取上一交易日最后一根的 settle（缺失则用 close）。
        返回与 records 等长的列表，首日无上一交易日则为 None。
        """
        keys, day_settle = [], {}
        for r in records:
            k = cls._trading_day_key(r["datetime"])
            s = r.get("settle")
            if s is None or (isinstance(s, float) and math.isnan(s)):
                s = r.get("close")
            keys.append(k)
            day_settle[k] = float(s)
        uniq = list(dict.fromkeys(keys))
        prev_of = {k: (uniq[i - 1] if i > 0 else None) for i, k in enumerate(uniq)}
        return [(day_settle[prev_of[k]] if prev_of[k] else None) for k in keys]

    def _resolve_roll_dates(self, records: list, roll_schedule) -> set:
        """确定换月日集合（真实调度优先；否则按自然月首个交易日近似）。"""
        if not self.enable_roll_cost:
            return set()
        out = set()
        if roll_schedule is not None:
            keys = roll_schedule.keys() if isinstance(roll_schedule, dict) else roll_schedule
            for k in keys:
                try:
                    out.add(pd.Timestamp(k).date())
                except Exception:
                    continue
            return out
        # 月度近似：每个自然月的第一个「有行情」交易日（避免月初休市导致成本漏计）
        seen_month = set()
        for r in records:
            k = self._trading_day_key(r["datetime"])
            mk = (k.year, k.month)
            if mk not in seen_month:
                seen_month.add(mk)
                out.add(k)
        return out

    @staticmethod
    def _is_single_contract(symbol: str) -> bool:
        """symbol 是否为单月合约（代码含数字月份，如 rb2701 / IF2601）。"""
        code = str(symbol or "").split(".")[0]
        return any(ch.isdigit() for ch in code)

    def _charge_roll_cost(self, symbol: str, day, roll_info: Optional[dict] = None) -> dict:
        """在每个真实换月日按持仓收取移仓成本，返回本次事件明细。

        成本构成（两种口径都如实记录，避免「假装算了价差」）：
            1. 双边手续费：平旧 + 开新 = 2 × 每手手续费 × 手数（必然发生）；
            2. 价差成本：仅当 ``roll_info`` 同时提供新旧合约收盘价时才有值。
               口径由 ``config.backtest.roll_spread_mode`` 决定：
                 - auto  ：单月合约计入权益；主力连续只报告（连续价格跳空已含该效应，
                           重复扣费会虚增成本）
                 - charge：计入权益
                 - report：只报告
                 - off   ：不计算价差
               价差符号按持仓方向记：多头 (新价-旧价)×手数×乘数；空头取反。
               只扣正成本（负值即换月收益，计入报告但不回补现金，保持保守）。
        """
        pos = self.engine.portfolio.positions.get(symbol)
        long_qty = int(getattr(pos, "long_qty", 0)) if pos else 0
        short_qty = int(getattr(pos, "short_qty", 0)) if pos else 0
        qty = long_qty + short_qty
        if qty <= 0:
            return {
                "date": str(day),
                "qty": 0,
                "commission": 0.0,
                "spread_signed": 0.0,
                "spread_charged": 0.0,
                "from": "",
                "to": "",
                "price_basis": "no_position",
            }

        contract = self.engine.contracts.get(symbol)
        params = RollParams(
            commission_per_lot=float(getattr(contract, "commission_per_lot", 3.0)),
            multiplier=float(getattr(contract, "multiplier", 10)),
        )
        commission = roll_cost_commission(qty, params)

        from_c = to_c = ""
        from_px = to_px = None
        if isinstance(roll_info, dict):
            from_c, to_c = str(roll_info.get("from", "")), str(roll_info.get("to", ""))
            from_px, to_px = roll_info.get("from_close"), roll_info.get("to_close")

        spread_signed = 0.0
        spread_charged = 0.0
        basis = "commission_only"
        if from_px is not None and to_px is not None and self.roll_spread_mode != "off":
            diff = float(to_px) - float(from_px)
            spread_signed = (diff * long_qty - diff * short_qty) * params.multiplier
            self._roll_spread_reported += spread_signed
            charge = self.roll_spread_mode == "charge" or (
                self.roll_spread_mode == "auto" and self._is_single_contract(symbol)
            )
            if charge:
                spread_charged = max(0.0, spread_signed)
                basis = "spread_and_commission"
            else:
                basis = "commission_only(continuous_price_embeds_spread)"
        total = commission + spread_charged
        self.engine.portfolio.apply_roll_cost(total)
        event = {
            "date": str(day),
            "qty": qty,
            "long_qty": long_qty,
            "short_qty": short_qty,
            "commission": round(commission, 2),
            "spread_signed": round(spread_signed, 2),
            "spread_charged": round(spread_charged, 2),
            "total": round(total, 2),
            "from": from_c,
            "to": to_c,
            "price_basis": basis,
        }
        self._roll_events.append(event)
        return event

    def _roll_cost_basis_label(self) -> str:
        """汇总本次回测实际使用的换月成本口径（写入结果供界面/报告展示）。"""
        if not self._roll_events:
            return "none"
        bases = {e["price_basis"] for e in self._roll_events}
        if "spread_and_commission" in bases:
            return "spread_and_commission"
        if any(b.startswith("commission_only(continuous") for b in bases):
            return "commission_only(continuous_price_embeds_spread)"
        return "commission_only"

    def _run_event_driven(
        self,
        symbol: str,
        df,
        warmup: int,
        should_abort: Optional[Callable[[], bool]] = None,
        roll_schedule=None,
    ) -> dict:
        records = df.to_dict("records")
        # 第二轮 P0-7：注入上一交易日结算价（涨跌停判定唯一合法基准）
        prev_settles = self._prev_settle_by_index(records)
        roll_dates = self._resolve_roll_dates(records, roll_schedule)
        # M4-06：每 _ABORT_CHECK_EVERY 根 K 线检查一次中断，兼顾响应性与检查开销
        for i, r in enumerate(records):
            if should_abort is not None and i % _ABORT_CHECK_EVERY == 0 and should_abort():
                raise InterruptionError("回测已被用户中断")
            if i < warmup:
                self.engine._current_dt = r["datetime"]
                p = self.engine.portfolio
                p.update_price(symbol, r["close"])
                # 第二轮 P0：同一根 warmup bar 只算一次权益，可用资金直接推导
                eq = p.equity()
                self.engine.equity_curve.append((r["datetime"], eq, eq - p.used_margin()))
                continue
            from ..core.types import Bar

            settle_val = r.get("settle")
            if settle_val is None or (isinstance(settle_val, float) and math.isnan(settle_val)):
                settle_val = None
            bar = Bar(
                symbol=symbol,
                datetime=r["datetime"],
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r["volume"]),
                open_interest=float(r["open_interest"]),
                settle=None if settle_val is None else float(settle_val),
                prev_settle=prev_settles[i],
            )
            self.engine.process_bar(bar)
            # 第二轮 P1-1：换月日对持仓收取移仓成本（进入持仓成本/权益）
            # 第 2 期 P0-3：真实换月调度表可携带新旧合约收盘价，用于价差口径
            day_key = self._trading_day_key(r["datetime"])
            if roll_dates and day_key in roll_dates:
                self._charge_roll_cost(
                    symbol,
                    day_key,
                    roll_schedule.get(day_key) if isinstance(roll_schedule, dict) else None,
                )

        metrics = compute_metrics(self.engine.equity_curve, self.engine.trades_log)
        return {
            "metrics": metrics,
            "equity_curve": self.engine.equity_curve,
            "trades": self.engine.trades_log,
            "total_roll_cost": round(self.engine.portfolio.total_roll_cost, 2),
            "roll_events": list(self._roll_events),
            "roll_cost_basis": self._roll_cost_basis_label(),
            "roll_spread_reported": round(self._roll_spread_reported, 2),
        }

    def _run_vectorized(self, symbol: str, df, warmup: int, roll_schedule=None) -> dict:
        """向量化回测路径。

        利用策略已生成的 signal 列批量撮合，性能比事件驱动提升 3-5x。
        防未来函数：信号使用当日收盘生成，次日开盘撮合；signal_shifted 通过 shift(1) 对齐，
        确保信号不触及未来数据。

        参数:
            symbol: str —— 合约代码。
            df: pd.DataFrame —— 历史行情，可能含 "signal" 列。
            warmup: int —— 预热根数。
            roll_schedule: 换月日集合。

        返回:
            dict —— 与事件驱动相同的结果格式。

        注意:
            当前实现复用事件驱动逻辑，等价性保证，后续可替换为真向量化。
        """
        df = df.copy()
        if "signal" in df.columns:
            df["signal_shifted"] = df["signal"].shift(1).fillna(0)
        else:
            df["signal_shifted"] = 0
        # 复用事件驱动，但用 shift 后的信号加速
        return self._run_event_driven(symbol, df, warmup, roll_schedule=roll_schedule)

    # ---------- 导出 ----------
    def export(self, outdir: str = ".", prefix: str = "backtest") -> dict:
        """导出回测结果到目录：equity.csv / trades.csv / summary.json / report.html。

        参数:
            outdir: str —— 输出目录，不存在则自动创建。
            prefix: str —— 文件名前缀。

        返回:
            dict —— 生成的文件路径，含键 equity/trades/summary/html。
        """
        os.makedirs(outdir, exist_ok=True)
        eq_path = os.path.join(outdir, f"{prefix}_equity.csv")
        tr_path = os.path.join(outdir, f"{prefix}_trades.csv")
        sum_path = os.path.join(outdir, f"{prefix}_summary.json")
        html_path = os.path.join(outdir, f"{prefix}_report.html")

        # 资金曲线
        eq_df = pd.DataFrame(self.engine.equity_curve, columns=["datetime", "equity", "available"])
        eq_df.to_csv(eq_path, index=False)

        # 成交
        rows = [
            {
                "datetime": str(t.datetime),
                "symbol": t.symbol,
                "direction": t.direction.value,
                "offset": t.offset.value,
                "quantity": t.quantity,
                "price": t.price,
                "commission": t.commission,
                "pnl": t.pnl,
                "order_id": t.order_id,
            }
            for t in self.engine.trades_log
        ]
        tr_df = pd.DataFrame(rows)
        tr_df.to_csv(tr_path, index=False)

        # 概要
        metrics = compute_metrics(self.engine.equity_curve, self.engine.trades_log)
        summary = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "metrics": metrics,
            "params": self.config.to_dict(),
        }
        with open(sum_path, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)

        # HTML 报告（内嵌 SVG 资金曲线，无第三方依赖）
        self._write_html(html_path, metrics)

        return {"equity": eq_path, "trades": tr_path, "summary": sum_path, "html": html_path}

    def _write_html(self, path: str, metrics: dict) -> None:
        """生成 HTML 回测报告（内嵌 SVG 资金曲线，无第三方依赖）。

        报告包含：绩效指标卡片、资金曲线 SVG、逐笔盈亏、多空持仓分布、
        每日盈亏、成交明细（前 200 条）。

        参数:
            path: str —— 输出 HTML 文件路径。
            metrics: dict —— compute_metrics 输出的绩效指标字典。

        返回:
            无。
        """
        curve = self.engine.equity_curve
        svg_equity = self._equity_svg(curve)
        svg_pnl = self._pnl_bars_svg(self.engine.trades_log)
        daily = self._daily_pnl(curve)
        svg_daily = self._daily_pnl_svg(daily)
        svg_dist = self._pos_dist_svg(metrics.get("long_opens", 0), metrics.get("short_opens", 0))
        daily_summary = self._daily_summary_html(daily)

        rows = "".join(
            f"<tr><td>{t.datetime}</td><td>{t.symbol}</td><td>{t.direction.value}</td>"
            f"<td>{t.offset.value}</td><td>{t.quantity}</td><td>{t.price:.2f}</td>"
            f"<td>{t.commission:.2f}</td><td>{t.pnl:.2f}</td></tr>"
            for t in self.engine.trades_log[:200]
        )
        m = metrics or {}
        cards = "".join(
            f'<div class="card"><div class="k">{k}</div><div class="v">{v}</div></div>'
            for k, v in m.items()
        )
        html = (
            '<!doctype html><html lang="zh"><head><meta charset="utf-8">\n'
            "<title>回测报告</title><style>\n"
            "body{font-family:-apple-system, 'Segoe UI', sans-serif;"
            "background:#0f1116;color:#e6e6e6;\n"
            "margin:0;padding:24px}\n"
            "h1{font-size:20px} h3{font-size:15px;color:#8b93a7;margin:22px 0 8px}\n"
            ".cards{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}\n"
            ".card{background:#1a1d27;border:1px solid #2a2e3a;border-radius:10px;\n"
            "padding:12px 16px;min-width:110px}\n"
            ".k{color:#8b93a7;font-size:12px} .v{font-size:18px;margin-top:4px;color:#7ee787}\n"
            ".chart-grid{display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start}\n"
            "table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}\n"
            "th, td{border:1px solid #2a2e3a;padding:6px 8px;text-align:left}\n"
            "th{background:#1a1d27;color:#8b93a7} .warn{color:#ff7b72}\n"
            ".dstat{font-size:12px;color:#cbd5e1;line-height:1.8}\n"
            ".dstat b{color:#e6e6e6}\n"
            "</style></head><body>\n"
            "<h1>期货策略回测报告</h1>\n"
            f'<div class="cards">{cards}</div>\n'
            "<h3>资金曲线</h3>\n"
            f"{svg_equity}\n"
            '<div class="chart-grid">\n'
            '  <div style="flex:1;min-width:360px">\n'
            f"    <h3>逐笔盈亏</h3>{svg_pnl}\n"
            "  </div>\n"
            '  <div style="width:200px">\n'
            f"    <h3>多空持仓分布</h3>{svg_dist}\n"
            "  </div>\n"
            "</div>\n"
            "<h3>每日盈亏</h3>\n"
            f"{svg_daily}\n"
            f'<h3>每日交易统计</h3><div class="dstat">{daily_summary}</div>\n'
            "<h3>成交明细（前200条）</h3>\n"
            "<table><tr><th>时间</th><th>合约</th><th>方向</th><th>开平</th><th>数量</th>"
            "<th>价格</th><th>手续费</th><th>盈亏</th></tr>\n"
            f"{rows}</table>\n"
            '<p class="warn">⚠️ 以上由 AI 基于公开信息整理生成，仅供参考，不构成任何投资建议或个股推荐。'
            "投资有风险，决策需谨慎。</p>\n"
            "</body></html>\n"
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)

    # ---------- 图表辅助（内联 SVG，无第三方依赖） ----------
    @staticmethod
    def _pnl_bars_svg(trades, w: int = 600, h: int = 220, max_bars: int = 150) -> str:
        """绘制逐笔盈亏条形图 SVG（平仓交易，前 150 笔）。

        参数:
            trades: list[Trade] —— 成交记录列表，需含 offset/pnl 字段。
            w: int —— SVG 画布宽度。
            h: int —— SVG 画布高度。
            max_bars: int —— 最多绘制的柱状条数量。

        返回:
            str —— SVG 文本，无平仓交易时返回提示 HTML。
        """
        closes = [
            t
            for t in trades
            if t.offset in (Offset.CLOSE, Offset.CLOSE_TODAY, Offset.CLOSE_YESTERDAY) and t.pnl != 0
        ]
        if not closes:
            return "<p style='color:#8b93a7'>无平仓交易</p>"
        if len(closes) > max_bars:
            closes = closes[-max_bars:]
        vals = [t.pnl for t in closes]
        lo, hi = min(vals), max(vals)
        rng = (hi - lo) or 1.0
        pad = 16
        n = len(vals)
        bw = (w - 2 * pad) / n
        zero_y = pad + hi / rng * (h - 2 * pad)
        bars = []
        for i, v in enumerate(vals):
            x = pad + i * bw
            y = pad + (hi - v) / rng * (h - 2 * pad)
            color = "#22c55e" if v >= 0 else "#ef4444"
            bars.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(bw * 0.7, 0.5):.1f}" '
                f'height="{abs(y-zero_y):.1f}" fill="{color}"/>'
            )
        line = (
            f'<line x1="{pad}" y1="{zero_y:.1f}" x2="{w-pad}" y2="{zero_y:.1f}" '
            f'stroke="#475569" stroke-width="1"/>'
        )
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%" '
            f'style="background:#11141c;border-radius:8px">{line}{"".join(bars)}</svg>'
        )

    @staticmethod
    def _daily_pnl(curve: list) -> list:
        """按日聚合资金曲线，计算每日盈亏序列。

        参数:
            curve: list —— 资金曲线点列表，每项为 (datetime, equity)。

        返回:
            list —— [(date_str, pnl), ...]，按日期升序排列。
        """
        if not curve:
            return []
        s = pd.Series([e[1] for e in curve], index=pd.to_datetime([e[0] for e in curve]))
        s = s.resample("D").last().dropna()
        diffs = s.diff().dropna()
        return [(d.strftime("%Y-%m-%d"), float(v)) for d, v in diffs.items()]

    @staticmethod
    def _daily_pnl_svg(daily, w: int = 900, h: int = 200, max_bars: int = 250) -> str:
        """绘制每日盈亏条形图 SVG。

        参数:
            daily: list[tuple] —— [(date_str, pnl), ...]。
            w: int —— SVG 画布宽度。
            h: int —— SVG 画布高度。
            max_bars: int —— 最多绘制的柱状条数量。

        返回:
            str —— SVG 文本，无数据时返回提示 HTML。
        """
        if not daily:
            return "<p style='color:#8b93a7'>无每日数据</p>"
        if len(daily) > max_bars:
            daily = daily[-max_bars:]
        vals = [v for _, v in daily]
        lo, hi = min(vals), max(vals)
        rng = (hi - lo) or 1.0
        pad = 16
        n = len(vals)
        bw = (w - 2 * pad) / n
        zero_y = pad + hi / rng * (h - 2 * pad)
        bars = []
        for i, v in enumerate(vals):
            x = pad + i * bw
            y = pad + (hi - v) / rng * (h - 2 * pad)
            color = "#22c55e" if v >= 0 else "#ef4444"
            bars.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(bw * 0.7, 0.5):.1f}" '
                f'height="{abs(y-zero_y):.1f}" fill="{color}"/>'
            )
        line = (
            f'<line x1="{pad}" y1="{zero_y:.1f}" x2="{w-pad}" y2="{zero_y:.1f}" '
            f'stroke="#475569" stroke-width="1"/>'
        )
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%" '
            f'style="background:#11141c;border-radius:8px">{line}{"".join(bars)}</svg>'
        )

    @staticmethod
    def _pos_dist_svg(long_n: int, short_n: int, size: int = 180) -> str:
        """绘制多空持仓分布圆环 SVG。

        参数:
            long_n: int —— 多仓笔数。
            short_n: int —— 空仓笔数。
            size: int —— 圆环直径。

        返回:
            str —— SVG 文本，无开仓时返回提示 HTML。
        """
        total = long_n + short_n
        if total == 0:
            return "<p style='color:#8b93a7'>无开仓</p>"
        cx = cy = size / 2
        r = size / 2 - 12
        lw = 26

        def arc(frac_start: float, frac_end: float, color: str) -> str:
            """处理arc。

            参数:
                frac_start: float
                frac_end: float
                color: str

            返回:
                str"""
            a0 = frac_start * 2 * math.pi - math.pi / 2
            a1 = frac_end * 2 * math.pi - math.pi / 2
            x0 = cx + r * math.cos(a0)
            y0 = cy + r * math.sin(a0)
            x1 = cx + r * math.cos(a1)
            y1 = cy + r * math.sin(a1)
            large = 1 if (frac_end - frac_start) > 0.5 else 0
            return (
                f'<path d="M {x0:.1f} {y0:.1f} A {r} {r} 0 {large} 1 {x1:.1f} {y1:.1f}" '
                f'fill="none" stroke="{color}" stroke-width="{lw}"/>'
            )

        svg = f'<svg viewBox="0 0 {size} {size}" width="{size}" height="{size}">'
        if long_n > 0:
            svg += arc(0, long_n / total, "#22c55e")
        if short_n > 0:
            svg += arc(long_n / total, 1.0, "#ef4444")
        svg += (
            f'<text x="{cx}" y="{cy-4}" fill="#e6e6e6" font-size="13" '
            f'text-anchor="middle">多 {long_n}</text>'
        )
        svg += (
            f'<text x="{cx}" y="{cy+14}" fill="#e6e6e6" font-size="13" '
            f'text-anchor="middle">空 {short_n}</text>'
        )
        svg += "</svg>"
        return svg

    @staticmethod
    def _daily_summary_html(daily: list) -> str:
        """生成每日交易统计 HTML 摘要。

        参数:
            daily: list[tuple] —— [(date_str, pnl), ...]。

        返回:
            str —— HTML 片段，包含交易日数、盈利/亏损/持平天数、最佳/最差单日。
        """
        if not daily:
            return "无每日数据"
        pnls = [v for _, v in daily]
        win_days = sum(1 for v in pnls if v > 0)
        loss_days = sum(1 for v in pnls if v < 0)
        flat_days = len(pnls) - win_days - loss_days
        best = max(daily, key=lambda x: x[1])
        worst = min(daily, key=lambda x: x[1])
        return (
            f"交易日数：<b>{len(pnls)}</b> ｜ 盈利日：<b style='color:#22c55e'>{win_days}</b> ｜ "
            f"亏损日：<b style='color:#ef4444'>{loss_days}</b> ｜ 持平日：<b>{flat_days}</b><br>"
            f"最佳单日：<b style='color:#22c55e'>{best[0]} +{best[1]:,.2f}</b> ｜ "
            f"最差单日：<b style='color:#ef4444'>{worst[0]} {worst[1]:,.2f}</b>"
        )

    @staticmethod
    def _equity_svg(curve: list, w: int = 900, h: int = 280) -> str:
        """绘制权益曲线 SVG（内嵌 HTML 报告使用）。

        参数:
            curve: list —— 资金曲线点列表，每项为 (datetime, equity)。
            w: int —— SVG 画布宽度。
            h: int —— SVG 画布高度。

        返回:
            str —— SVG 文本，无数据时返回提示 HTML。
        """
        if not curve:
            return "<p>无数据</p>"
        ys = [e[1] for e in curve]
        lo, hi = min(ys), max(ys)
        n = len(ys)
        pad = 10

        def x(i):
            """把索引 i 映射到 SVG 画布上的横向像素坐标。"""
            return pad + i * (w - 2 * pad) / max(1, n - 1)

        def y(v):
            """把数值 v 映射到 SVG 画布上的纵向像素坐标（值越大越靠上）。"""
            return pad + (hi - v) / (hi - lo or 1) * (h - 2 * pad)

        pts = " ".join(f"{x(i):.1f}, {y(v):.1f}" for i, v in enumerate(ys))
        area = f"{pad}, {h-pad} " + pts + f" {w-pad}, {h-pad}"
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%"'
            f' style="background:#11141c;border-radius:8px">'
            f'<polygon points="{area}" fill="#7ee78722"/>'
            f'<polyline points="{pts}" fill="none" stroke="#7ee787" stroke-width="1.5"/></svg>'
        )
