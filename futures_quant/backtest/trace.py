"""可追溯与可复现工具：数据指纹、成交/资金曲线摘要、代码版本、run_id。

设计原则：
    - 只做「事实记录」，不改任何数值计算；
    - 同一输入 + 同一代码版本必然得到同一 run_id 与同一摘要，
      因此「按 run_id 复跑并校验」不依赖数据库里的时间戳；
    - 指纹算法使用 numpy 连续缓冲区 sha1，1600 根 bar 约 1ms 量级，
      对回测耗时的影响可忽略（实测见 docs/diagnosis/phase8_backtest_scale.md）。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterable, Optional

# 参与数据指纹的数值列（顺序固定，保证跨平台一致）
_FP_COLUMNS = ("open", "high", "low", "close", "volume", "open_interest")


@dataclass(frozen=True)
class DataFingerprint:
    """一份行情窗口的指纹：行数 + 首末日期 + 数值 sha1。"""

    sha1: str
    rows: int
    first: Optional[str]
    last: Optional[str]

    @property
    def short(self) -> str:
        return self.sha1[:12]

    def as_dict(self) -> dict:
        return {
            "sha1": self.sha1,
            "short": self.short,
            "rows": self.rows,
            "first": self.first,
            "last": self.last,
        }


def fingerprint_frame(df: Any) -> DataFingerprint:
    """计算行情 DataFrame 的确定性指纹。

    为什么不用文件 sha1：数据源可能是合成/内存拼接，没有对应文件；
    对本窗口的「行数 + 首末日期 + 数值缓冲区」做 sha1，既能校验
    「复跑拿到的是同一段数据」，又不会把实现细节（换行/编码）纳入。
    """
    import pandas as pd

    n = int(len(df))
    if n == 0:
        return DataFingerprint(sha1="", rows=0, first=None, last=None)
    ts = pd.to_datetime(df["datetime"]).astype("int64").to_numpy()
    cols = [c for c in _FP_COLUMNS if c in df.columns]
    arr = df[cols].to_numpy(dtype="float64", copy=False)
    h = hashlib.sha1()
    h.update(n.to_bytes(8, "little"))
    h.update(ts.tobytes())
    h.update(arr.tobytes())
    first = str(pd.Timestamp(df["datetime"].iloc[0]))
    last = str(pd.Timestamp(df["datetime"].iloc[-1]))
    return DataFingerprint(sha1=h.hexdigest(), rows=n, first=first, last=last)


def _round(v: Any, nd: int = 6) -> Any:
    """数值统一取 6 位小数，避免浮点尾差让摘要漂移。"""
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return v


def _attr(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _enum_value(v: Any) -> Any:
    return getattr(v, "value", v)


def trades_digest(trades: Iterable[Any]) -> str:
    """逐笔成交摘要：日期/方向/开平/数量/价格/手续费/盈亏/乘数。"""
    rows = []
    for t in trades or []:
        rows.append(
            [
                str(_attr(t, "datetime", "")),
                str(_attr(t, "symbol", "")),
                _enum_value(_attr(t, "direction", "")),
                _enum_value(_attr(t, "offset", "")),
                int(_attr(t, "quantity", 0) or 0),
                _round(_attr(t, "price", 0.0)),
                _round(_attr(t, "commission", 0.0)),
                _round(_attr(t, "pnl", 0.0)),
                _round(_attr(t, "multiplier", 1.0)),
            ]
        )
    payload = json.dumps(rows, ensure_ascii=False, separators=(", ", ":"), default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def equity_digest(curve: Iterable[Any]) -> str:
    """资金曲线摘要：[(时间, 权益, 可用资金)]，权益/可用取 6 位小数。"""
    rows = []
    for p in curve or []:
        try:
            d, eq, avail = p[0], p[1], p[2]
        except (TypeError, ValueError, IndexError):
            continue
        rows.append([str(d), _round(eq), _round(avail)])
    payload = json.dumps(rows, ensure_ascii=False, separators=(", ", ":"), default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def metrics_digest(metrics: dict) -> str:
    payload = json.dumps(
        metrics or {}, ensure_ascii=False, sort_keys=True, separators=(", ", ":"), default=str
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def code_version() -> dict:
    """代码版本：git commit + 是否存在未提交改动 + 包版本号。

    只读操作（rev-parse / status），不写 git；仓库缺失或 git 不可用时
    返回 commit=None 并标注 source="unavailable"，绝不编造哈希。
    """
    from ..runtime import app_base_dir
    from .. import __version__ as pkg_version

    root = app_base_dir()
    out = {
        "package_version": str(pkg_version),
        "commit": None,
        "dirty": None,
        "source": "unavailable",
    }
    if not os.path.isdir(os.path.join(root, ".git")):
        return out
    try:
        commit = subprocess.run(
            ["git", "-C", root, "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if commit.returncode == 0:
            out["commit"] = commit.stdout.strip() or None
            out["source"] = "git"
        status = subprocess.run(
            ["git", "-C", root, "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if status.returncode == 0:
            out["dirty"] = bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def make_run_id(params_hash: str, data_fp: str, code: Optional[dict] = None) -> str:
    """按「参数 + 数据指纹 + 代码版本」派生确定性 run_id。

    同输入必然同 id；任何一项变化都会换 id，因此 id 本身就是复现承诺。
    """
    ver = code or code_version()
    raw = "|".join(
        [
            str(params_hash),
            str(data_fp),
            str(ver.get("commit") or "nogit"),
            str(ver.get("package_version") or ""),
        ]
    )
    return "bt_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def result_hash(
    metrics: dict, trades_fp: str, equity_fp: str, data_fp: str, params_hash: str
) -> str:
    """结果内容摘要：同输入同代码重跑应逐位相同（用于复跑校验）。"""
    raw = "|".join(
        [metrics_digest(metrics), str(trades_fp), str(equity_fp), str(data_fp), str(params_hash)]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "DataFingerprint",
    "fingerprint_frame",
    "trades_digest",
    "equity_digest",
    "metrics_digest",
    "code_version",
    "make_run_id",
    "result_hash",
]
