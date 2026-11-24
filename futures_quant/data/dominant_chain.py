"""主力合约链：多合约抓取 → 主力识别 → 换月调度 / 当前主力报价（第 2 期 P0-3）。

背景（见 ``docs/diagnosis/phase7_full_survey.md`` B 节）
------------------------------------------------------
``data/dominant.py`` 只能对「调用方提供的多合约宽表」做主力识别，生产代码没有
任何地方构造该宽表，因此回测一直走「每自然月首个交易日」的近似换月，换月成本
的**发生日期与手数**都是错的。本模块补齐这四段缺口中的前两段：

    1. 多合约链抓取（``fetch_contract_chain``）；
    2. 宽表构造 + 主力识别 + 换月事件（``roll_schedule_from_chain``）；
    3. 回测接线由 ``app/backtest_service.py`` 读取本模块的调度表；
    4. 界面所需的「当前主力合约」快照（``dominant_quote``）。

硬约定（与阶段 0 数据可信化一致）
--------------------------------
- **绝不合成**：底层 feed 返回合成行情时直接抛 ``DominantChainError``，不做任何
  随机/插值补全；取不到数据时返回 ``ok=False`` + 明确原因，由界面显示「不可用」。
- **绝不静默回退**：链数据不完整（超时/合约缺口）时 ``ChainResult.is_complete=False``，
  回测接线会据此显式报错，而不是偷偷换成自然月近似。
- 不写数据库、不写日志文件；只复用既有 feed 的磁盘缓存（``data/sina_cache``）。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .base import DataFeed, evaluate_staleness, get_provenance
from .contract_specs import get_contract_spec
from .dominant import identify_dominant, roll_transitions
from .market_data import daily_snapshot
from .synthetic import universe_code

# 链抓取默认参数（单次联网预算 ≤ 3 分钟，失败即停并记录）
DEFAULT_DEADLINE_S = 165.0
DEFAULT_MAX_CONTRACTS = 64
DEFAULT_WORKERS = 4
DEFAULT_LOOKAHEAD_MONTHS = 13  # 主力合约最多约 12 个月后交割

# 当前主力报价的进程内短期缓存（UI 反复切品种时不重复联网）
_QUOTE_CACHE: Dict[tuple, Tuple[float, dict]] = {}
_QUOTE_CACHE_LOCK = threading.Lock()
QUOTE_CACHE_TTL_S = 300.0

_REQUIRED_COLS = ("datetime", "open", "high", "low", "close", "volume", "open_interest")


class DominantChainError(RuntimeError):
    """主力合约链不可用（无真实数据 / 数据不完整 / 遭遇合成源）。

    调用方必须把该错误显式呈现给用户，**不得**回退成自然月近似换月。
    """


# ---------------------------------------------------------------------------
# 1. 合约枚举与抓取
# ---------------------------------------------------------------------------
def contract_months(
    product: str, start, end, lookahead_months: int = DEFAULT_LOOKAHEAD_MONTHS
) -> List[str]:
    """枚举覆盖 [start, end] 窗口所需的月份合约代码。

    规则：某交易日 t 的候选合约 = 交割月落在 [t 当月, t 当月 + lookahead] 的合约，
    因此整段窗口的并集 = [start 当月, end 当月 + lookahead]。
    例：``contract_months("rb", "2024-01-01", "2026-09-30")`` →
    ``['rb2401', ..., 'rb2710']``（缺失月份由抓取层记为 missing，不影响其它合约）。

    参数:
        product: 品种代码（rb / RB / rb.SHFE 均可，内部按字母段归一化）
        start / end: 窗口起止（可被 pandas 解析）
        lookahead_months: 向前看的交割月数（默认 13，覆盖约一年后交割的远月）
    返回:
        合约代码列表（按交割月升序）
    """
    # 保留调用方大小写（新浪代码大小写不敏感，但沿用既有缓存文件名可避免重复落盘）
    raw = str(product or "").split(".")[0]
    letters = "".join(ch for ch in raw if not ch.isdigit())
    code = letters or (universe_code(product) or raw)
    first = pd.Timestamp(start).to_period("M")
    last = pd.Timestamp(end).to_period("M") + int(lookahead_months)
    out: List[str] = []
    p = first
    while p <= last:
        out.append(f"{code}{p.year % 100:02d}{p.month:02d}")
        p = p + 1
    return out


@dataclass
class ChainResult:
    """多合约链抓取结果（含完整性标记，禁止调用方静默忽略）。"""

    product: str
    contracts: Dict[str, pd.DataFrame] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)  # 返回空数据（多为未上市/已摘牌）
    failed: List[str] = field(default_factory=list)  # 抓取异常（必须视为不完整）
    truncated: bool = False  # 是否因超时/合约上限提前停止
    stopped_reason: str = ""  # 提前停止原因（空串表示正常完成）
    elapsed_s: float = 0.0
    provenance: dict = field(default_factory=dict)

    @property
    def is_complete(self) -> bool:
        """链是否完整（无抓取异常且未被截断）。

        注意：``missing``（空数据）不算不完整——多数品种只挂牌部分月份，
        空返回是正常现象，但会随结果一并上报缺口数量。
        """
        return bool(self.contracts) and not self.truncated and not self.failed

    def available_between(self) -> Tuple[Optional[pd.Timestamp], Optional[pd.Timestamp]]:
        """链内最早/最晚一根 K 线时间（用于完整性判断与界面展示）。"""
        lo = min(
            (df["datetime"].iloc[0] for df in self.contracts.values() if len(df)), default=None
        )
        hi = max(
            (df["datetime"].iloc[-1] for df in self.contracts.values() if len(df)), default=None
        )
        return lo, hi


def _normalize_frame(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """统一列名/时间类型/排序，保留 settle（若源提供）。缺失必需列则视为不可用。"""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return None
    if not set(_REQUIRED_COLS).issubset(set(df.columns)):
        return None
    keep = list(_REQUIRED_COLS)
    if "settle" in df.columns:
        keep.append("settle")
    out = df[keep].copy()
    out["datetime"] = pd.to_datetime(out["datetime"])
    out = out.sort_values("datetime").drop_duplicates("datetime").reset_index(drop=True)
    # pandas 部分操作不保证透传 attrs，这里显式保留来源元数据（可信化要求）
    out.attrs = dict(df.attrs)
    return out if len(out) else None


def fetch_contract_chain(
    feed: DataFeed,
    product: str,
    start,
    end,
    *,
    lookahead_months: int = DEFAULT_LOOKAHEAD_MONTHS,
    max_contracts: int = DEFAULT_MAX_CONTRACTS,
    deadline_s: float = DEFAULT_DEADLINE_S,
    max_workers: int = DEFAULT_WORKERS,
    period: str = "D",
) -> ChainResult:
    """抓取品种多个月份合约的日线，合并成主力识别所需的多合约链。

    有界策略：并发 4 路（受 ``http_client`` 单域令牌桶约束，实际仍≈1 req/s），
    整体受 ``deadline_s`` 与 ``max_contracts`` 双重封顶；超时即停止并置
    ``truncated=True``，已取到的数据照常返回，绝不补造缺失合约。

    异常:
        DominantChainError: 一个合约都取不到，或底层 feed 明确返回合成行情。
    """
    codes = contract_months(product, start, end, lookahead_months)
    result = ChainResult(product=universe_code(product) or str(product))
    t0 = time.monotonic()

    if len(codes) > int(max_contracts):
        result.truncated = True
        result.stopped_reason = (
            f"所需合约 {len(codes)} 个超过上限 {max_contracts}，" f"仅抓取前 {max_contracts} 个"
        )
        codes = codes[: int(max_contracts)]
    if not codes:
        raise DominantChainError(f"{product} 在 {start}~{end} 无可枚举的月份合约")

    synthetic_hit: List[str] = []

    def _one(code: str) -> Tuple[str, Optional[pd.DataFrame], dict]:
        """抓单个合约（仅 IO，不触碰 UI/共享状态）。"""
        df = feed.get_history(code, "2000-01-01", "2100-01-01", period=period)
        prov = get_provenance(df)
        return code, _normalize_frame(df), prov

    pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)))
    futures = {pool.submit(_one, c): c for c in codes}
    try:
        for fut in as_completed(futures):
            code = futures[fut]
            if time.monotonic() - t0 > deadline_s:
                # 超时：取消未开始的合约，已完成的照常保留
                result.truncated = True
                result.stopped_reason = f"超过单次联网预算 {deadline_s:.0f}s，" f"剩余合约未抓取"
                for f in futures:
                    f.cancel()
                break
            try:
                code, df, prov = fut.result()
            except Exception as exc:  # noqa: BLE001 - 单合约失败不应拖垮整链
                result.failed.append(code)
                result.stopped_reason = (
                    result.stopped_reason or f"{code} 抓取异常：{type(exc).__name__}: {exc}"
                )
                continue
            if prov.get("is_synthetic"):
                synthetic_hit.append(code)
            if df is None:
                result.missing.append(code)
                continue
            result.contracts[code] = df
            if result.provenance == {}:
                result.provenance = dict(prov)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    result.elapsed_s = round(time.monotonic() - t0, 2)
    if synthetic_hit:
        raise DominantChainError(
            f"底层数据源对 {synthetic_hit[0]} 等合约返回合成行情，"
            f"不能用于真实主力识别（禁止合成冒充真实）"
        )
    if not result.contracts:
        raise DominantChainError(
            f"{product} 在 {start}~{end} 未取到任何单月合约日线"
            f"（共尝试 {len(codes)} 个，缺失 {len(result.missing)} 个）"
        )

    # 以主力合约（数据最新者）的来源作为链来源；陈旧判定在报价层按 as_of 做
    if result.provenance.get("data_source") == "unknown":
        result.provenance = {
            "data_source": getattr(feed, "source_label", "unknown"),
            "is_synthetic": False,
            "is_stale": False,
            "as_of": None,
            "note": "自定义 feed 未标注来源",
        }
    result.provenance["note"] = result.provenance.get("note") or ""
    return result


# ---------------------------------------------------------------------------
# 2. 主力识别与换月调度
# ---------------------------------------------------------------------------
def _wide_table(chain: ChainResult) -> pd.DataFrame:
    """把链内各合约拼成 ``['date', 'contract', 'volume', 'open_interest']`` 宽表。

    仅保留成交量/持仓量为正的行：未成交的挂牌日不应参与排名。
    """
    rows: List[dict] = []
    for code, df in chain.contracts.items():
        sub = df[["datetime", "volume", "open_interest"]]
        sub = sub[(sub["volume"] > 0) | (sub["open_interest"] > 0)]
        for rec in sub.itertuples(index=False):
            rows.append(
                {
                    "date": rec.datetime,
                    "contract": code,
                    "volume": float(rec.volume),
                    "open_interest": float(rec.open_interest),
                }
            )
    if not rows:
        raise DominantChainError("多合约链内所有合约成交量/持仓量均为 0，无法识别主力")
    return pd.DataFrame(rows)


def _stabilize_mapping(mapping: Dict[pd.Timestamp, str], min_hold_days: int = 3) -> Dict:
    """抑制主力判定的单日抖动（成交量/持仓量在换月窗口内互相超越）。

    做法：把映射压成连续区间；对「持续时间 < min_hold_days 且非最后一段」的
    区间，沿用前一段主力代码。这样换月日由真实趋势决定，而不是单日排名噪声。
    """
    items = sorted(mapping.items())
    if not items:
        return {}
    runs: List[Tuple[str, List[pd.Timestamp]]] = []
    for d, c in items:
        if runs and runs[-1][0] == c:
            runs[-1][1].append(d)
        else:
            runs.append((c, [d]))
    out: Dict[pd.Timestamp, str] = {}
    prev = None
    for i, (c, dates) in enumerate(runs):
        is_last = i == len(runs) - 1
        use = c
        if prev is not None and len(dates) < int(min_hold_days) and not is_last:
            use = prev
        for d in dates:
            out[d] = use
        prev = use
    return out


def dominant_mapping(chain: ChainResult, min_hold_days: int = 3) -> Dict[pd.Timestamp, str]:
    """链 → (交易日 → 主力合约) 映射（已做抖动抑制）。"""
    wide = _wide_table(chain)
    raw = identify_dominant(wide, chain.product)
    return _stabilize_mapping(raw, min_hold_days=min_hold_days)


def _last_close_on_or_before(df: pd.DataFrame, day) -> Optional[float]:
    """取某合约在指定日期（含）之前最后一根的收盘价；无数据返回 None。"""
    if df is None or len(df) == 0:
        return None
    sub = df[df["datetime"].dt.date <= day]
    if len(sub) == 0:
        return None
    try:
        return float(sub["close"].iloc[-1])
    except Exception:  # noqa: BLE001
        return None


def roll_schedule_from_chain(
    chain: ChainResult,
    min_hold_days: int = 3,
) -> Tuple[Dict, dict]:
    """链 → 换月调度表 ``{date: {...}}``，供 ``Backtester.run(roll_schedule=...)``。

    每个换月事件包含：
        from / to：换出/换入合约代码
        from_close / to_close：换月日两合约收盘价（取不到则为 None）
        price_basis：``close_on_roll_day`` 或 ``missing_quote``

    返回:
        (schedule, stats)；stats 记录换月次数、缺报价次数、识别出的主力区间。
    """
    mapping = dominant_mapping(chain, min_hold_days=min_hold_days)
    transitions = roll_transitions(mapping)
    schedule: Dict = {}
    missing_quotes = 0
    for d, prev_c, cur_c in transitions:
        day = pd.Timestamp(d).date()
        from_px = _last_close_on_or_before(chain.contracts.get(prev_c), day)
        to_px = _last_close_on_or_before(chain.contracts.get(cur_c), day)
        if from_px is None or to_px is None:
            missing_quotes += 1
        schedule[day] = {
            "from": prev_c,
            "to": cur_c,
            "from_close": from_px,
            "to_close": to_px,
            "price_basis": (
                "close_on_roll_day"
                if from_px is not None and to_px is not None
                else "missing_quote"
            ),
        }
    stats = {
        "num_rolls": len(transitions),
        "missing_quotes": missing_quotes,
        "chain_complete": chain.is_complete,
        "contracts_used": len(chain.contracts),
        "contracts_missing": len(chain.missing),
        "first_day": str(mapping and min(mapping.keys()))[:10],
        "last_day": str(mapping and max(mapping.keys()))[:10],
        "stopped_reason": chain.stopped_reason,
        "provenance": dict(chain.provenance),
    }
    return schedule, stats


def build_roll_schedule(feed: DataFeed, product: str, start, end, **kwargs) -> Tuple[Dict, dict]:
    """一步生成换月调度表（抓链 + 识别 + 换月事件）。

    参数:
        feed: 行情源（SinaFeed / 本地 feed / 测试 fake feed）
        product: 品种代码
        start / end: 回测区间
        **kwargs: 透传 ``fetch_contract_chain``（lookahead_months / deadline_s /
                  max_workers / max_contracts / period）
    异常:
        DominantChainError: 链不可用或不完整（调用方必须显式呈现，禁止回退自然月）
    """
    chain = fetch_contract_chain(feed, product, start, end, **kwargs)
    if not chain.is_complete:
        raise DominantChainError(
            f"{product} 主力合约链不完整，拒绝代替真实换月：{chain.stopped_reason}"
            f"（已取到 {len(chain.contracts)} 个合约，缺失 {len(chain.missing)} 个）"
        )
    schedule, stats = roll_schedule_from_chain(chain)
    if not schedule:
        raise DominantChainError(
            f"{product} 在 {start}~{end} 未识别出任何换月事件"
            f"（合约链 {len(chain.contracts)} 个），无法替代自然月近似"
        )
    return schedule, stats


# ---------------------------------------------------------------------------
# 3. 当前主力合约报价（界面用）
# ---------------------------------------------------------------------------
def _delivery_of(code: str) -> Tuple[int, int]:
    """从合约代码解析交割年月（rb2701 → (2027, 1)）；失败返回 (9999, 99)。"""
    s = str(code)
    tail = s[-4:]
    if tail.isdigit() and len(s) > 4:
        return 2000 + int(tail[:2]), int(tail[2:])
    return 9999, 99


def clear_quote_cache() -> None:
    """清空进程内主力报价缓存（测试与手动强制刷新用）。"""
    with _QUOTE_CACHE_LOCK:
        _QUOTE_CACHE.clear()


def dominant_quote(
    product: str,
    feed: Optional[DataFeed] = None,
    *,
    now=None,
    horizon_months: int = 8,
    deadline_s: float = 150.0,
    max_workers: int = DEFAULT_WORKERS,
    ttl_s: float = QUOTE_CACHE_TTL_S,
    use_cache: bool = True,
) -> dict:
    """取「目标品种的当前主力合约」快照（界面数据 + 逻辑的唯一入口）。

    返回字典（``ok=True``）:
        dominant: {contract, delivery, last, chg, chg_pct, volume, open_interest,
                   settle(可空), prev_close}
        near / next: 近月 / 次近月合约代码（仅代码，取自链内仍在交易的合约）
        roll: {last_roll_date, from, to, days_since, next_roll_hint}
        as_of / is_stale / data_source / note：来源可信化元数据
        warnings: 缺口/降级文字列表
    ``ok=False`` 时仅含 ``reason``，**绝不**返回任何编造的主力合约。

    缓存: 进程内 TTL 缓存（默认 300s），键为 (品种, 当日, 数据源标识)。
    """
    if feed is None:
        raise DominantChainError("dominant_quote 需要显式传入行情源 feed")

    today = pd.Timestamp(now).date() if now is not None else pd.Timestamp.now().date()
    key = (
        universe_code(product) or str(product),
        str(today),
        getattr(feed, "source_label", type(feed).__name__),
    )
    now_ts = time.monotonic()
    if use_cache:
        with _QUOTE_CACHE_LOCK:
            hit = _QUOTE_CACHE.get(key)
            if hit and now_ts - hit[0] <= float(ttl_s):
                return dict(hit[1])

    first = pd.Timestamp(today) - pd.DateOffset(months=2)
    start = first.strftime("%Y-%m-01")
    end = today.strftime("%Y-%m-%d")
    try:
        chain = fetch_contract_chain(
            feed,
            product,
            start,
            end,
            lookahead_months=int(horizon_months),
            deadline_s=deadline_s,
            max_workers=max_workers,
        )
    except DominantChainError as exc:
        return {"ok": False, "product": universe_code(product) or str(product), "reason": str(exc)}

    # 抓取异常/超时会让主力判定不完整，宁可显示「不可用」也不给出可能是错的主力
    if chain.failed:
        return {
            "ok": False,
            "product": chain.product,
            "reason": (
                f"{len(chain.failed)} 个合约抓取失败"
                f"（{', '.join(chain.failed[:3])}…），主力判定不完整"
            ),
        }
    if chain.truncated:
        return {
            "ok": False,
            "product": chain.product,
            "reason": f"多合约链抓取超时：{chain.stopped_reason}",
        }

    reference = max(df["datetime"].iloc[-1].date() for df in chain.contracts.values())
    # 仍在交易的合约：最后一根不早于链内最新交易日的 7 天内
    active = {
        code: df
        for code, df in chain.contracts.items()
        if df["datetime"].iloc[-1].date() >= reference - pd.Timedelta(days=7)
    }
    if not active:
        return {
            "ok": False,
            "product": chain.product,
            "reason": "链内没有仍在交易的合约（可能全部已摘牌）",
        }

    mapping = dominant_mapping(chain)
    if not mapping:
        return {"ok": False, "product": chain.product, "reason": "主力识别失败：多合约宽表为空"}
    dom_day = max(mapping.keys())
    dom_code = mapping[dom_day]
    dom_df = chain.contracts.get(dom_code)
    if dom_df is None:
        return {
            "ok": False,
            "product": chain.product,
            "reason": f"主力 {dom_code} 缺少行情数据（数据缺失，不补造）",
        }

    mult = float(get_contract_spec(dom_code)["multiplier"])
    snap = daily_snapshot(dom_df.tail(60), mult)
    settle = None
    if "settle" in dom_df.columns:
        val = dom_df["settle"].iloc[-1]
        if pd.notna(val):
            settle = float(val)

    active_sorted = sorted(active.keys(), key=_delivery_of)
    near = active_sorted[0] if active_sorted else dom_code
    nxt = active_sorted[1] if len(active_sorted) > 1 else ""

    transitions = roll_transitions(mapping)
    past = [t for t in transitions if pd.Timestamp(t[0]) <= dom_day]
    roll = {
        "last_roll_date": None,
        "from": "",
        "to": "",
        "days_since": None,
        "next_roll_hint": "下一换月日由成交/持仓迁移决定，无法预先确定",
    }
    if past:
        d, frm, to = past[-1]
        roll.update(
            {
                "last_roll_date": str(pd.Timestamp(d).date()),
                "from": frm,
                "to": to,
                "days_since": int(len(pd.bdate_range(pd.Timestamp(d), pd.Timestamp(dom_day))) - 1),
            }
        )

    as_of = dom_df["datetime"].iloc[-1]
    stale, why = evaluate_staleness(as_of, "D", now=pd.Timestamp(today))
    prov = dict(get_provenance(dom_df))
    warnings: List[str] = []
    if chain.missing:
        warnings.append(f"{len(chain.missing)} 个候选合约无数据（未上市/已摘牌）")
    if chain.truncated:
        warnings.append(f"链抓取提前停止：{chain.stopped_reason}")
    if stale:
        warnings.append(why)
    if settle is None:
        warnings.append("数据源未提供结算价，界面显示为空")

    payload = {
        "ok": True,
        "product": chain.product,
        "dominant": {
            "contract": dom_code,
            "delivery": f"{_delivery_of(dom_code)[0]}-{_delivery_of(dom_code)[1]:02d}",
            "last": snap["last"],
            "prev_close": snap["prev_close"],
            "chg": snap["chg"],
            "chg_pct": snap["chg_pct"],
            "volume": snap["volume_day"],
            "open_interest": snap["oi_now"],
            "settle": settle,
            "trading_day": str(snap["trading_day"]),
        },
        "near": near,
        "next": nxt,
        "roll": roll,
        "as_of": as_of,
        "is_stale": bool(stale or prov.get("is_stale")),
        "is_synthetic": False,  # 合成源已在抓取层直接抛错
        "data_source": prov.get("data_source", "unknown"),
        "note": prov.get("note", ""),
        "warnings": warnings,
        "chain": {
            "contracts_used": len(chain.contracts),
            "contracts_missing": len(chain.missing),
            "elapsed_s": chain.elapsed_s,
            "complete": chain.is_complete,
        },
    }
    if use_cache:
        with _QUOTE_CACHE_LOCK:
            _QUOTE_CACHE[key] = (now_ts, dict(payload))
    return payload


__all__ = [
    "DominantChainError",
    "ChainResult",
    "contract_months",
    "fetch_contract_chain",
    "dominant_mapping",
    "roll_schedule_from_chain",
    "build_roll_schedule",
    "dominant_quote",
    "clear_quote_cache",
]
