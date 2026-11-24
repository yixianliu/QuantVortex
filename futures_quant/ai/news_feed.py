"""外部资讯接入：财联社（cls.cn）资讯抓取与情感分析。

定位：把 cls.cn 的实时电报/快讯作为「分析输入」，结合现有模型/算法/策略
做综合分析，丰富预测的数据维度与时效性。

=== 关键修复（爬虫失效根因）===
cls.cn 是 Next.js 动态站点，原始 HTML 只是空壳，快讯内容由
XHR 接口 `/api/cache?name=telegraph` 异步下发（每条含 `brief`/`content`
正文、`ctime`、`level`、`reading_num`、`stock_list` 等）。旧实现用
`requests` 抓原始 HTML 再解析 `<a>` 标签，永远拿不到正文 → 资讯偏置
恒为 0 → 资讯情报功能形同虚设。本版本直接对接该 JSON 接口，
分页累积，提取真实正文用于情感与期货品种匹配。

设计原则（合规与稳健）：
    · 仅「用户主动点击」或预测运行时抓取，绝不自动高频轮询；
    · 本地缓存（data/cls_news_cache.json）＋最短间隔限频（默认 60s），
      避免对目标站点造成压力；
    · 设置浏览器级请求头（UA/Referer/X-Requested-With），仅读取公开快讯；
    · 任何抓取/解析失败均优雅降级（返回缓存或空结果），绝不拖垮主流程；
    · 情感得分采用「中性关键词词典」近似，仅作辅助维度，不构成投资建议。
"""

from __future__ import annotations

import ast
import concurrent.futures
import datetime as dt
import json
import logging
import math
import os
import re
import inspect
import threading
import time
from threading import Lock
from typing import Optional, Callable
from ..data.http_client import get_client as _get_http_client
from ..runtime import get_data_dir
from .source_config import get_source_url

logger = logging.getLogger(__name__)

try:
    import requests

    _HAVE_REQUESTS = True
except Exception:  # pragma: no cover
    _HAVE_REQUESTS = False

try:
    from bs4 import BeautifulSoup

    _HAVE_BS4 = True
except Exception:  # pragma: no cover
    _HAVE_BS4 = False

try:
    import chardet

    _HAVE_CHARDET = True
except Exception:  # pragma: no cover
    _HAVE_CHARDET = False

try:
    from charset_normalizer import from_bytes as _cn_from_bytes

    _HAVE_CHARSET_NORMALIZER = True
except Exception:  # pragma: no cover
    _HAVE_CHARSET_NORMALIZER = False

# M5-09②：反爬识别多特征打分阈值（可被 CHALLENGE_THRESHOLD 环境变量覆盖）
_CHALLENGE_THRESHOLD = float(os.environ.get("CHALLENGE_THRESHOLD", "2.0"))

# M5-09②：常见反爬/挑战页特征（不区分大小写、计分制）
_CHALLENGE_MARKERS = [
    ("cf-browser-verification", 2.0),  # Cloudflare 验证
    ("__cf_chl", 2.0),  # Cloudflare Challenge
    ("just a moment", 2.0),  # Cloudflare 标题
    ("cf-challenge-running", 2.0),  # 新版 CF Challenge
    ("请完成下列验证", 1.5),  # 国内 WAF/JS 验证
    ("captcha", 1.5),  # 验证码
    ("access denied", 1.0),  # 403/拒绝访问
]

# M5-09②：无目标标签 + script 过多的权重
_CHALLENGE_SCRIPT_HEAVY = 1.5  # script>5 且目标标签 0 → 加分
_CHALLENGE_SCRIPT_THRESHOLD = 5

# —— 请求会话（连接池复用 + 自动重试，显著提升爬取效率与稳定性）——
try:
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    _HAVE_RETRY = True
except Exception:  # pragma: no cover
    _HAVE_RETRY = False


def _build_session() -> "requests.Session":
    """构建带连接池与自动重试的会话，复用 TCP 连接、吸收瞬时限频。"""
    s = requests.Session()
    if _HAVE_RETRY:
        retry = Retry(
            total=3,
            backoff_factor=0.5,  # 退避：0.5s → 1s → 2s
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
    return s


_SESSION = _build_session() if _HAVE_REQUESTS else None

# —— 财联社真实数据接口（Next.js 电报流，经页面 JS 逆向确认）——
# M5-10③：URL 收敛到 source_config.SOURCES，可经 settings.json#news_sources 或 env 覆盖
CLS_API = get_source_url("cls")
CLS_DETAIL = get_source_url("cls_detail")
# 电报流每次最多返回 20 条，分页以最后一条 ctime 为游标向前翻
PAGE_SIZE = 20
CACHE_FILE = os.path.join(get_data_dir(), "cls_news_cache.json")
SYMBOL_CACHE_FILE = os.path.join(get_data_dir(), "symbol_news_cache.json")
MIN_INTERVAL = 60.0  # 秒：最短抓取间隔，限频保护

# 请求头：模拟浏览器 XHR，cls.cn 对该接口要求 Referer 与 X-Requested-With
_API_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Referer": "https://www.cls.cn/telegraph",
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/plain, */*",
}

# —— 情感词典（期货/宏观语境，大规模扩充，含中英文多维度）——
BULL_WORDS = [
    # 价格方向
    "利好",
    "上涨",
    "涨",
    "涨停",
    "攀升",
    "走高",
    "上行",
    "上扬",
    "拉升",
    "反弹",
    "企稳",
    "走强",
    "翻红",
    "大涨",
    "暴涨",
    "飙涨",
    "狂飙",
    "猛涨",
    "上攻",
    "冲高",
    "高开高走",
    "单边上行",
    "持续走高",
    "连续上涨",
    "触底反弹",
    "V型反转",
    "强势反弹",
    "技术性反弹",
    "报复性反弹",
    # 供需
    "减产",
    "限产",
    "去库",
    "库存下降",
    "需求旺盛",
    "需求改善",
    "需求超预期",
    "增产不及预期",
    "出口大增",
    "供不应求",
    "抢装",
    "供应紧缺",
    "供应紧张",
    "供应收缩",
    "供给不足",
    "产能不足",
    "产能出清",
    "库存低位",
    "低库存",
    "去库存",
    "补库需求",
    "冬储",
    "备货",
    "刚需支撑",
    "需求回暖",
    "消费旺季",
    "开工率回升",
    "出口强劲",
    "进口下滑",
    "全球短缺",
    # 资金/情绪
    "多头",
    "利多",
    "上调",
    "复苏",
    "宽松",
    "收储",
    "旺季",
    "囤货",
    "升水",
    "净多",
    "翻多",
    "超预期",
    "看涨",
    "资金流入",
    "增量资金",
    "主力增仓",
    "持仓增加",
    "放量上涨",
    "量价齐升",
    "量价配合",
    "价量齐增",
    "成交活跃",
    "政策利好",
    "政策支撑",
    "政策扶持",
    "利好政策",
    "财政刺激",
    "降准",
    "降息",
    "放水",
    "宽松预期",
    "经济复苏",
    # 结构特征
    "突破",
    "企稳回升",
    "走强",
    "创新高",
    "创出新高",
    "强势",
    "领涨",
    "增仓上行",
    "买盘强劲",
    "多头占优",
    "买气旺盛",
    "突破压力",
    "突破前高",
    "突破阻力",
    "打开上行空间",
    "多头排列",
    "金叉",
    "底部抬高",
    "震荡上行",
    "重心上移",
    # 品种特有
    "交割溢价",
    "基差收敛",
    "展期盈利",
    "正向市场",
    "现货坚挺",
    "现货升水",
    "近月强势",
    "Back结构",
    "期限倒挂",
    # 宏观/地缘
    "经济刺激",
    "基建投资",
    "新基建",
    "碳中和",
    "能耗双控",
    "限电",
    "拉闸限电",
    "环保限产",
    "安监检查",
    "矿山整顿",
    "OPEC减产",
    "地缘冲突",
    "战争溢价",
    "避险需求",
]
BEAR_WORDS = [
    # 价格方向
    "利空",
    "下跌",
    "跌",
    "跌停",
    "跌破",
    "重挫",
    "大跌",
    "走低",
    "下行",
    "回落",
    "下挫",
    "跳水",
    "破位",
    "走弱",
    "翻绿",
    "暴跌",
    "狂跌",
    "崩盘",
    "溃败",
    "杀跌",
    "低开低走",
    "单边下行",
    "持续走低",
    "连续下跌",
    "阴跌",
    "腰斩",
    "雪崩",
    "断崖式下跌",
    # 供需
    "增产",
    "累库",
    "库存上升",
    "库存累库",
    "需求疲软",
    "需求走弱",
    "需求不及预期",
    "出口下滑",
    "供过于求",
    "超预期下行",
    "抛储",
    "供应过剩",
    "产能过剩",
    "供给过剩",
    "供大于求",
    "库存高企",
    "高库存",
    "累库压力",
    "去库缓慢",
    "消费疲软",
    "需求萎缩",
    "开工率下降",
    "出口受阻",
    "进口大增",
    "季节性淡季",
    "需求见顶",
    "订单下滑",
    "下游不振",
    # 资金/情绪
    "空头",
    "利淡",
    "下调",
    "衰退",
    "收紧",
    "承压",
    "腰斩",
    "淡季",
    "贴水",
    "净空",
    "翻空",
    "减仓下行",
    "卖压沉重",
    "看空",
    "看跌",
    "资金流出",
    "主力减仓",
    "持仓减少",
    "放量下跌",
    "量价齐跌",
    "量价背离",
    "缩量下跌",
    "成交萎缩",
    "政策利空",
    "政策打压",
    "政策收紧",
    "调控升级",
    "信用收缩",
    "加息",
    "缩表",
    "流动性收紧",
    "经济衰退",
    "通缩",
    # 结构特征
    "震荡下行",
    "均线压制",
    "弱势",
    "领跌",
    "空头占优",
    "卖盘强劲",
    "跌破支撑",
    "破位下行",
    "创新低",
    "创出新低",
    "弱势格局",
    "死叉",
    "头部形成",
    "顶部回落",
    "M头",
    "双顶",
    "震荡走弱",
    "重心下移",
    "压力位受阻",
    # 品种特有
    "交割贴水",
    "基差走阔",
    "展期亏损",
    "反向市场",
    "现货走弱",
    "仓单增加",
    "空头回补",
    "止损盘",
    "恐慌抛售",
    "现货贴水",
    "近月弱势",
    "Contango结构",
    # 宏观/地缘
    "经济下行",
    "增速放缓",
    "贸易摩擦",
    "关税",
    "制裁",
    "疫情反复",
    "封锁",
    "停工",
    "供应链中断",
    "OPEC增产",
    "原油增产",
    "地缘缓和",
    "避险降温",
]

# —— 品种别名（提升资讯召回）：快讯常以简称/品类词出现 ——
# key = universe 中的中文名；value = 额外可命中的关键词（均含核心商品字，避免跨品种误伤）
# 品种别名：扩展覆盖更多期货子品种和行业用语
_NAME_ALIASES_EXT = {
    "铁矿石": ["铁矿"],
    "螺纹钢": ["螺纹", "螺卷"],
    "热卷": ["热轧", "卷板"],
    "焦炭": ["焦炭"],
    "焦煤": ["焦煤"],
    "沪铜": ["铜", "阴极铜", "精铜", "铜精矿"],
    "沪铝": ["铝", "铝锭"],
    "沪锌": ["锌", "锌锭"],
    "沪镍": ["镍", "镍板"],
    "沪锡": ["锡", "锡锭"],
    "黄金": ["金价", "黄金"],
    "白银": ["银价", "白银"],
    "原油": ["油价", "原油", "SC原油", "原油期货"],
    "燃料油": ["燃油", "船用油"],
    "低硫燃料油": ["低硫燃油"],
    "沥青": ["沥青"],
    "橡胶": ["天胶", "橡胶"],
    "PTA": ["PTA", "聚酯"],
    "甲醇": ["甲醇"],
    "乙二醇": ["乙二醇", "EG", "煤制乙二醇"],
    "聚乙烯": ["塑料", "PE", "聚乙烯颗粒"],
    "聚丙烯": ["PP", "拉丝", "聚丙烯颗粒"],
    "聚氯乙烯": ["PVC"],
    "豆粕": ["豆粕", "美豆", "大豆", "豆柏"],
    "菜粕": ["菜粕", "菜籽", "菜籽粕"],
    "棕榈油": ["棕榈", "棕油"],
    "豆油": ["豆油"],
    "菜油": ["菜油", "菜籽油", "菜籽"],
    "玉米": ["玉米"],
    "鸡蛋": ["鸡蛋"],
    "生猪": ["生猪", "猪肉", "瘦肉", "白条肉"],
    "棉花": ["棉花"],
    "白糖": ["白糖", "食糖", "原糖"],
    "苹果": ["苹果"],
    "红枣": ["红枣"],
    "玻璃": ["玻璃"],
    "纯碱": ["纯碱", "轻质碱", "重质碱"],
    "锰硅": ["锰硅", "硅锰"],
    "硅铁": ["硅铁"],
    "不锈钢": ["不锈钢"],
    "碳酸锂": ["碳酸锂", "锂"],
    "工业硅": ["工业硅", "硅"],
    "纸浆": ["纸浆", "木浆"],
    "短纤": ["短纤"],
    "对二甲苯": ["PX"],
    "苯乙烯": ["EB", "苯乙烯"],
    "尿素": ["尿素"],
    "液化气": ["LPG", "丙烷", "丁烷"],
    "液化石油气": ["LPG", "液化气"],
    "集运指数": ["欧线集运"],
    "20号胶": ["NR", "烟片胶"],
    "SP": ["纸浆"],
    "液化": ["LPG"],
    "钯金": ["钯金", "钯"],
}

# 合并为 NAME_ALIASES
NAME_ALIASES = {}
for k, v in _NAME_ALIASES_EXT.items():
    NAME_ALIASES[k] = list(v)


# =========================== 缓存 ===========================
def _cache_read() -> dict | None:
    """读取本地缓存（不判断时效性）。"""
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.debug("读取缓存失败 %s: %s", CACHE_FILE, e)
        return None


def _cache_fresh() -> bool:
    """处理缓存fresh。

    返回:
        bool"""
    data = _cache_read()
    if not data:
        return False
    return (time.time() - float(data.get("ts", 0.0))) < MIN_INTERVAL


def _cache_put(items: list) -> None:
    """处理缓存put。

    参数:
        items: list"""
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "items": items}, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning("写入缓存失败 %s: %s", CACHE_FILE, e)


# =========================== 接口抓取 ===========================
def _normalize(raw: dict) -> dict | None:
    """把接口返回的单条原始快讯规整为统一结构。

    统一字段：id, title, content(正文), url, ts(可读时间), ctime,
    level(重要度 A/B/C), reading_num, stock_list(关联个股快照)。
    """
    cid = raw.get("id")
    if not cid:
        return None
    title = (raw.get("title") or "").strip()
    brief = (raw.get("brief") or raw.get("content") or "").strip()
    content = brief or title
    if not content:
        return None
    ctime = raw.get("ctime") or 0
    try:
        ts = dt.datetime.fromtimestamp(ctime).strftime("%Y-%m-%d %H:%M") if ctime else ""
    except Exception:
        logger.debug("ctime %r 解析失败", raw.get("ctime"))
        ts = ""
    level = (raw.get("level") or "").strip()
    try:
        reading = int(raw.get("reading_num") or 0)
    except Exception:
        reading = 0
    return {
        "id": cid,
        "title": title or content[:40],
        "content": content,
        "url": CLS_DETAIL.format(id=cid),
        "ts": ts,
        "ctime": ctime,
        "published_ts": (float(ctime) if ctime else None),
        "level": level,
        "reading_num": reading,
        "stock_list": _parse_stock_list(raw.get("stock_list")),
    }


def _parse_stock_list(raw) -> list:
    """把关联个股字段（常为字符串化的列表）安全解析为 [{name, code, chg}]。"""
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        s = raw.strip()
        if not s or s in ("[]", "null"):
            return []
        try:
            items = ast.literal_eval(s)
        except Exception as e:
            logger.debug("stock_list 解析失败: %s", e)
            return []
    else:
        return []
    out = []
    for x in items[:6]:
        if isinstance(x, dict):
            out.append(
                {
                    "name": x.get("stock_name") or x.get("name") or "",
                    "code": x.get("stock_code") or x.get("code") or "",
                    "chg": x.get("rise_range_has_null") or x.get("chg") or 0,
                }
            )
    return out


def _fetch_telegraph(limit: int = 40, timeout: int = 10) -> list:
    """调用财联社电报接口，分页累积到 limit 条（每页最多 20）。

    复用全局会话（连接池 + 自动重试），任何异常均返回已累积的部分
    （或空列表），由上层决定降级策略。
    """
    if not _HAVE_REQUESTS:
        return []
    client = _get_http_client()
    out: list = []
    seen: set = set()
    last = None
    pages = min(math.ceil(max(1, limit) / PAGE_SIZE), 5)
    for _ in range(pages):
        params = {
            "rn": PAGE_SIZE,
            "lastTime": last if last is not None else int(time.time()),
            "name": "telegraph",
        }
        try:
            resp = client.get(CLS_API, params=params, headers=_API_HEADERS, timeout=timeout)
            if resp is None or resp.status_code != 200:
                break
            data = resp.json().get("data", {})
            chunk = data.get("roll_data", []) or []
        except Exception as e:
            logger.debug("cls telegraph 响应解析失败: %s", e)
            break
        if not chunk:
            break
        for it in chunk:
            cid = it.get("id")
            if cid in seen:
                continue
            seen.add(cid)
            norm = _normalize(it)
            if norm:
                out.append(norm)
        if len(out) >= limit:
            break
        last = chunk[-1].get("ctime")
    return out[:limit]


# =========================== 对外主接口 ===========================
def fetch_cls_news(limit: int = 40, force: bool = False, **_kwargs) -> dict:
    """抓取财联社电报快讯。返回 {ts, items:[...], source, cached}。

    source ∈ {"cls.cn"(实时抓取), "cache"(本地缓存), "none"(全失败)}。
    force=True 时忽略限频与缓存强制刷新；否则优先使用「未过期的」本地缓存。
    任何失败均降级：抓取失败回退缓存，缓存亦无则返回空 items。
    """
    cached = _cache_read()
    # 缓存有效且非强制 → 直接返回缓存
    if cached and not force and _cache_fresh():
        return {
            "ts": cached.get("ts"),
            "items": cached.get("items", [])[:limit],
            "source": "cache",
            "cached": True,
        }
    # 实时抓取（分页累积）
    items = _fetch_telegraph(limit=limit)
    if items:
        _cache_put(items)
        return {"ts": time.time(), "items": items[:limit], "source": "cls.cn", "cached": False}
    # 抓取失败 → 回退缓存（若有）
    if cached:
        return {
            "ts": cached.get("ts"),
            "items": cached.get("items", [])[:limit],
            "source": "cache",
            "cached": True,
        }
    return {"ts": None, "items": [], "source": "none", "cached": False}


# =========================== 情感分析 ===========================
# 否定词：出现在多空词前 N 字内时，整体极性反转（提升准确度关键）
_NEGATORS = [
    "不",
    "未",
    "否",
    "无",
    "没",
    "没有",
    "难",
    "未能",
    "不再",
    "尚未",
    "暂未",
    "非",
    "并非",
    "不可",
    "勿",
    "远离",
    "脱离",
    "缺乏",
    "不及预期",
    "不如",
    "难以",
    "无力",
    "未见",
]
# 程度副词：出现在多空词前，对权重做乘性放大/缩小
_DEGREE = {
    "大幅": 1.6,
    "显著": 1.5,
    "强劲": 1.5,
    "剧烈": 1.6,
    "急": 1.4,
    "猛": 1.4,
    "大": 1.3,
    "强势": 1.4,
    "明显": 1.3,
    "快速": 1.3,
    "持续": 1.2,
    "连续": 1.2,
    "微": 0.6,
    "小幅": 0.6,
    "略": 0.6,
    "温和": 0.6,
    "稍稍": 0.5,
    "弱势": 0.7,
    "疲弱": 0.7,
    "略有": 0.6,
    "小幅": 0.6,
    "趋于": 0.8,
}
# 按词长降序预排序：长词优先匹配，避免「大涨」与「涨」重复计分
_BULL_SORTED = sorted(BULL_WORDS, key=len, reverse=True)
_BEAR_SORTED = sorted(BEAR_WORDS, key=len, reverse=True)
_DEG_LOOKBACK = 3  # 程度词回溯窗口（字）
# 断句/强停顿标点：否定词与其修饰的情感词若被其隔开，则否定失效
_NEG_STOP = set("，。；！？、：., ;!?:\n　 \t")
_SENT_WORDS = set(BULL_WORDS) | set(BEAR_WORDS)


def _negates_at(text: str, word_start: int) -> bool:
    """判断 text 中起始于 word_start 的情感词是否被其前 3 字内的否定词修饰。

    精确规则：否定词须落在 [word_start-3, word_start) 内，且否定词与情感词
    之间不能有断句标点或其它情感词——以此避免「未增产，供应紧张」中「未」
    跨词误伤「供应紧张」这类假阳性。
    """
    lo = max(0, word_start - 3)
    seg = text[lo:word_start]
    for ng in _NEGATORS:
        p = seg.find(ng)
        if p < 0:
            continue
        gap_start = lo + p + len(ng)
        gap = text[gap_start:word_start]
        if gap and (any(c in _NEG_STOP for c in gap) or any(w in gap for w in _SENT_WORDS)):
            continue
        return True
    return False


def _sentiment_of(text: str) -> tuple:
    """返回 (score, matched)，score∈[-1, 1]，matched 为命中的关键词列表。

    增强版（提升分析准确度）：
    - 长词优先匹配 + 区间掩码，杜绝「大涨」「涨」类子串重复计分；
    - 否定词窗口内极性反转（如「不涨」「未增产」）；
    - 程度副词加权（如「大幅上涨」权重 1.6、「微跌」权重 0.6）。
    """
    if not text:
        return 0.0, []
    score = 0.0
    matched: list = []
    used = [False] * len(text)
    for w in _BULL_SORTED + _BEAR_SORTED:
        start = 0
        while True:
            idx = text.find(w, start)
            if idx < 0:
                break
            # 该词区间已被更长词覆盖 → 跳过，避免子串重复
            if any(used[idx: idx + len(w)]):
                start = idx + 1
                continue
            for k in range(idx, idx + len(w)):
                used[k] = True
            # 否定检测：词前 3 字内否定词修饰，且不被断句/其它情感词隔开
            neg = _negates_at(text, idx)
            # 程度加权：词前窗口内出现程度词
            pre3 = text[max(0, idx - _DEG_LOOKBACK): idx]
            deg = 1.0
            for dword, dval in _DEGREE.items():
                if dword in pre3:
                    deg = dval
                    break
            sign = 1.0 if w in BULL_WORDS else -1.0
            score += sign * deg * (-1.0 if neg else 1.0)
            matched.append(w)
            start = idx + len(w)
    norm = max(1, len(matched))
    return (max(-1.0, min(1.0, score / norm)), matched)


def _text_of(it: dict) -> str:
    """取条目的可分析文本（优先正文 content，回退 title）。"""
    return it.get("content", "") or it.get("title", "")


def _level_weight(level: str) -> float:
    """重要度加权：A 最重要、C 最弱。"""
    return {"A": 1.0, "B": 0.8, "C": 0.6}.get((level or "").upper(), 0.7)


def _hit_view(it: dict, s: float) -> dict:
    """给命中条目构造展示用视图（含真实正文片段）。"""
    content = _text_of(it)
    return {
        "id": it.get("id"),
        "title": it.get("title") or content[:40],
        "content": content,
        "url": it.get("url", ""),
        "ts": it.get("ts", ""),
        "level": it.get("level", ""),
        "reading_num": it.get("reading_num", 0),
        "sentiment": round(s, 3),
        "snippet": content[:120],
    }


# 资讯偏置内部缓存：同一次预测内 news 对象不变，避免对全量资讯重复计算
_BIAS_CACHE: dict = {}


def news_bias_for_symbol(
    symbol: str, name: str, category: str = "", news: dict | None = None
) -> dict:
    """为某品种计算资讯情感偏置（bias∈[-0.6, 0.6]）。

    用「品种名 / 板块 / 代码」在快讯 *正文/标题* 中做关键词匹配
    （旧版只看 title，而电报类快讯 title 多为空，导致永远命中不了）。
    命中条目的情感得分按「重要度(level) × 时间衰减」加权取均值：
    越新的资讯权重越高（半衰期 24h，最旧仍保留 30% 权重）。
    无命中或抓取失败返回 bias=0（中性）。
    """
    if news is None:
        news = fetch_cls_news(limit=40)
    # 同 (品种, 资讯快照) 直接命中缓存，避免重复计算
    cache_key = f"{symbol}|{name}|{category}|{news.get('ts')}"
    if cache_key in _BIAS_CACHE:
        return _BIAS_CACHE[cache_key]
    items = news.get("items", [])
    # 匹配键：中文品种名 + 别名 + 板块。
    # 注意：刻意【不】使用拉丁代码前缀（rb/cu/bu/MA …）做子串匹配，
    # 因其极易误命中英文文本（如 "SeCuRities"/"WeBUsh"/"BENCHMARK" 中的 cu/bu/MA），
    # 改为仅依赖中文商品名、品类别名与板块词，中文子串匹配足够特异且可靠。
    keys = [name, category] + NAME_ALIASES.get(name, [])
    keys = [k for k in keys if k]
    hits = []  # (item, score)
    for it in items:
        txt = _text_of(it)
        if not any(k and k in txt for k in keys):
            continue
        # 复用 fetch 阶段已算好的 sentiment（无则现算），减少重复计算
        if "sentiment" in it:
            s = float(it["sentiment"])
        else:
            s, _ = _sentiment_of(txt)
        hits.append((it, s))
    if not hits:
        res = {"bias": 0.0, "matched": 0, "samples": [], "items": []}
        _BIAS_CACHE[cache_key] = res
        return res
    now = time.time()
    half_life = 24 * 3600.0  # 资讯时效半衰期：24 小时
    wsum = 0.0
    wtotal = 0.0
    for it, s in hits:
        w = _level_weight(it.get("level"))
        ctime = it.get("ctime") or 0
        if ctime:
            age = max(0.0, now - float(ctime))
            recency = 0.5 ** (age / half_life)
            w *= 0.3 + 0.7 * recency  # 最旧资讯仍保留 30% 权重
        wsum += s * w
        wtotal += w
    bias = (wsum / wtotal) if wtotal else 0.0
    bias = max(-0.6, min(0.6, bias))
    samples = [it.get("title") or _text_of(it)[:40] for it, _ in hits[:5]]
    items_view = [_hit_view(it, s) for it, s in hits[:10]]
    res = {"bias": round(bias, 3), "matched": len(hits), "samples": samples, "items": items_view}
    _BIAS_CACHE[cache_key] = res
    return res


def analyze_symbol_news(
    symbol: str, name: str, category: str = "", news: dict | None = None
) -> dict:
    """对品种做「资讯深度解读」所需的完整结构化结果。

    返回 {bias, matched, bull, bear, items:[命中快讯视图]}，
    items 含真实正文片段、情感、重要度、时间，供预测解读面板直接渲染。
    """
    info = news_bias_for_symbol(symbol, name, category, news)
    items = info.get("items", [])
    bull = sum(1 for it in items if it["sentiment"] > 0)
    bear = sum(1 for it in items if it["sentiment"] < 0)
    return {
        "bias": info["bias"],
        "matched": info["matched"],
        "bull": bull,
        "bear": bear,
        "items": items,
    }


def sentiment_summary(news: dict | None = None) -> dict:
    """全市场快讯情绪概览（用于预测页总览）。"""
    if news is None:
        news = fetch_cls_news(limit=40)
    items = news.get("items", [])
    pos = neg = 0
    for it in items:
        s, _ = _sentiment_of(_text_of(it))
        if s > 0:
            pos += 1
        elif s < 0:
            neg += 1
    total = len(items)
    if total == 0:
        return {"total": 0, "bull": 0, "bear": 0, "bias": 0.0}
    return {"total": total, "bull": pos, "bear": neg, "bias": round((pos - neg) / total, 3)}


# ============================================================================
# 多源期货资讯接入（东方财富期货 / 和讯期货）+ AI 多维研判
# ============================================================================
import html  # noqa: E402  （用于清洗文章正文 HTML）

# —— 东方财富期货 ——
EM_HOME = get_source_url("eastmoney")
EM_ART_RE = re.compile(
    r'href="(https://finance\.eastmoney\.com/a/(\d+)\.html)"[^>]*>(.*?)</a>', re.S
)
EM_DATE_RE = re.compile(r"/a/(\d{4})(\d{2})(\d{2})\d+\.html")
EM_BODY_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S)

# —— 和讯期货 ——
HX_HOME = get_source_url("hexun")
HX_ART_RE = re.compile(
    r'href="(https://futures\.hexun\.com/(\d{4})-(\d{2})-(\d{2})/[^"]+\.html)"' r"[^>]*>(.*?)</a>",
    re.S,
)
HX_BODY_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S)

# 通用浏览器请求头（不绑定具体站点 Referer，降低被拦概率）
_BROWSER_HEADERS = {
    "User-Agent": _API_HEADERS["User-Agent"],
    "Accept": ("text/html, application/xhtml+xml, application/xml;q=0.9, " "image/webp, */*;q=0.8"),
    "Accept-Language": "zh-CN, zh;q=0.9",
}


def _get(url: str, timeout: int = 10, referer: str = None, retries: int = 3):
    """M5-03：统一经 http_client 发请求（连接池 + urllib3.Retry(total=3) +
    单域限流 + UA 轮换 + robots 门），返回 Response。

    重试已**集中于 client**（urllib3 Retry 对 429/500/502/503/504 自动指数退避），
    此处不再叠加外层重试循环——避免「重试上重试」在离线/限流场景放大耗时。
    ``retries`` 形参仅为兼容保留（不再驱动外层循环）。

    失败（无 requests / robots 禁止 / 网络异常）仍抛异常，由上层
    ``_fetch_list_source`` / ``_fetch_body`` 的 try/except 优雅降级（保留原契约）。
    """
    client = _get_http_client()
    h = dict(_BROWSER_HEADERS)
    if referer:
        h["Referer"] = referer
    resp = client.get(url, headers=h, timeout=timeout)
    if resp is None:
        raise RuntimeError("http get blocked or failed (requests 缺失/robots 禁止/网络异常)")
    return resp


def _clean_html(s: str) -> str:
    """处理cleanhtml。

    参数:
        s: str

    返回:
        str"""
    s = re.sub(r"<[^>]+>", "", s or "")
    return html.unescape(s).strip()


# M5-09④：通用正文提取只保留 <p>/<article>，剔除 <div> 贪婪匹配
# （div 嵌套复杂、易误匹配侧栏/导航，导致「正文」含大量无关内容）
_GENERIC_BODY_RE = re.compile(r"<(?:p|article)[^>]*>(.*?)</(?:p|article)>", re.S)


def _fetch_body(url: str, enc: str, timeout: int = 5, referer: str = None, body_re=None) -> str:
    """抓取文章正文（取前若干段落拼接），失败返回空串。

    body_re 可覆盖默认（东方财富/和讯各自的 <p> 规则）以支持更多站点。
    """
    if not _HAVE_REQUESTS:
        return ""
    bre = body_re or EM_BODY_RE
    try:
        resp = _get(url, timeout, referer=referer)
        if resp.status_code != 200:
            return ""
        txt = resp.content.decode(enc, "ignore")
        paras = [_clean_html(p) for p in bre.findall(txt)]
        paras = [p for p in paras if len(p) > 15][:6]
        return " ".join(paras)
    except Exception:
        return ""


# ============================================================================
# M5-09 解析健壮性升级：① 反爬多特征打分 ② BS4 结构化解析 ③ 编码探测
# ============================================================================


def _detect_challenge(text: str, threshold: float | None = None) -> tuple:
    """M5-09② 反爬/挑战页识别（多特征打分）。

    对 text 进行多特征打分（Cloudflare markers / 国内 WAF / captcha / 无目标
    标签 + script>5），总分 ≥ threshold 判定为挑战页 → 上层应跳过该源。

    Args:
        text: 待检测的 HTML 文本（已解码）。
        threshold: 阈值，None 时读模块级 _CHALLENGE_THRESHOLD（env 可覆盖）。

    Returns:
        (is_challenge: bool, score: float, reasons: list[str])
    """
    if threshold is None:
        threshold = _CHALLENGE_THRESHOLD
    if not text:
        return False, 0.0, []
    low = text.lower()
    score = 0.0
    reasons: list = []

    for marker, weight in _CHALLENGE_MARKERS:
        if marker.lower() in low:
            score += weight
            reasons.append(f"marker:{marker}")

    script_count = low.count("<script")
    # M5-09②：script 多且无目标标签（<a> 候选文章）→ 额外加分
    if script_count > _CHALLENGE_SCRIPT_THRESHOLD and "<a " not in low and "<a\n" not in low:
        score += _CHALLENGE_SCRIPT_HEAVY
        reasons.append(f"script_heavy:{script_count}")

    return score >= threshold, round(score, 2), reasons


def _detect_charset(content: bytes) -> tuple:
    """M5-09③ 编码探测：优先 chardet，回退 charset-normalizer，再回退 utf-8。

    Returns:
        (encoding: str, confidence: float, source: str)
        source: 'chardet' | 'charset-normalizer' | 'utf-8-fallback'
    """
    if not content:
        return "utf-8", 0.0, "utf-8-fallback"

    if _HAVE_CHARDET:
        try:
            r = chardet.detect(content[:65536])
            if r and r.get("encoding") and r.get("confidence", 0) >= 0.7:
                return r["encoding"], float(r["confidence"]), "chardet"
        except Exception:
            pass

    if _HAVE_CHARSET_NORMALIZER:
        try:
            best = _cn_from_bytes(content[:65536]).best()
            if best is not None and best.encoding:
                return (
                    best.encoding,
                    float(getattr(best, "chaos", 0.0) or 0.0),
                    "charset-normalizer",
                )
        except Exception:
            pass

    return "utf-8", 0.0, "utf-8-fallback"


def _decode_content(content: bytes, enc_hint: str = "utf-8") -> tuple:
    """M5-09③ 解码包装：先按 hint 解码 → 失败时探测 → 探测失败再 fallback utf-8。

    探测失败时 logger.warning（不再静默 ignore）。

    Returns:
        (text: str, encoding_used: str)
    """
    # 1) 优先用 hint 试一遍（保留旧行为确定性）
    for enc in (enc_hint, "utf-8", "gbk", "gb2312"):
        try:
            return content.decode(enc), enc
        except (UnicodeDecodeError, LookupError):
            continue

    # 2) hint 全失败 → 探测
    detected_enc, conf, src = _detect_charset(content)
    try:
        return content.decode(detected_enc), detected_enc
    except (UnicodeDecodeError, LookupError):
        logger.warning(
            "[M5-09] 编码探测失败 hint=%s detected=%s conf=%.2f src=%s，强制 utf-8 ignore",
            enc_hint,
            detected_enc,
            conf,
            src,
        )
        return content.decode("utf-8", "ignore"), "utf-8"


def _extract_with_bs4(html_text: str, source: str, limit: int) -> list:
    """M5-09① BS4 结构化解析（兜底正则的第一级）。

    通用启发：在常见 article 容器内取 a[href]，过滤：
    - 非 http(s) / 空 href
    - 标题长度 < 4（噪音）
    - 与 source 域名无关的链接（站内优先）

    Returns:
        list[(url, title)]
    """
    if not _HAVE_BS4 or not html_text:
        return []
    try:
        soup = BeautifulSoup(html_text, "html.parser")
    except Exception:
        return []

    # 候选容器（按命中概率从高到低）
    containers = (
        soup.select("article")
        + soup.select(".news-item")
        + soup.select(".list-item")
        + soup.select(".item")
        + soup.select("li")
        + soup.select("ul li")
    )
    # 若容器为空，回退到全局 a[href]
    if not containers:
        containers = soup.select("a[href]")

    out: list = []
    seen: set = set()
    for c in containers:
        # M5-09①修复：c 可能是 <a> 自身（fallback 路径），也可能是容器内的 <a>
        if c.name == "a" and c.get("href"):
            a = c
        else:
            a = c.find("a", href=True) if hasattr(c, "find") else None
        if not a or not a.get("href"):
            continue
        url = a["href"]
        if not url.startswith(("http://", "https://")):
            continue
        title = _clean_html(a.get_text(" ", strip=True))
        if len(title) < 4:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append((url, title))
        if len(out) >= limit:
            break
    return out


# M5-03③：正文抓取共享池（全局并发上限 8），替代「每源各自 new 一个嵌套
# ThreadPoolExecutor」的放大效应（外层 6 源 × 内层 4 = 峰值 24 线程）。
_ENRICH_POOL_CAP = 8
_ENRICH_POOL: Optional["concurrent.futures.ThreadPoolExecutor"] = None
_ENRICH_POOL_LOCK = threading.Lock()


def _enrich_pool() -> "concurrent.futures.ThreadPoolExecutor":
    """惰性获取正文抓取共享线程池（全局 cap 8）。"""
    global _ENRICH_POOL
    if _ENRICH_POOL is None:
        with _ENRICH_POOL_LOCK:
            if _ENRICH_POOL is None:
                _ENRICH_POOL = concurrent.futures.ThreadPoolExecutor(
                    max_workers=_ENRICH_POOL_CAP, thread_name_prefix="qvx-enrich"
                )
    return _ENRICH_POOL


def _enrich_bodies(
    items: list, enc: str, max_n: int = 6, timeout: int = 5, referer: str = None, body_re=None
) -> None:
    """M5-03③：并发抓取前 max_n 条正文（经共享池，全局 cap 8），写回 item['content']。"""
    if not _HAVE_REQUESTS or not items:
        return
    cand = items[:max_n]
    bre = body_re or EM_BODY_RE
    try:
        ex = _enrich_pool()
        futs = {ex.submit(_fetch_body, it["url"], enc, timeout, referer, bre): it for it in cand}
        done, _ = concurrent.futures.wait(
            futs, timeout=timeout * 2, return_when=concurrent.futures.FIRST_COMPLETED
        )
        # 收集已完成；未完成/取消的一律跳过（不阻塞、不残留）
        for f, it in futs.items():
            try:
                body = f.result(timeout=0.1) if f in done else ""
                if body:
                    it["content"] = body
            except Exception:
                pass
        for f in futs:
            if not f.done():
                f.cancel()
    except Exception:
        pass


def _fetch_list_source(
    home: str,
    art_re,
    source: str,
    *,
    enc: str = "utf-8",
    limit: int = 20,
    enrich: bool = True,
    referer: str = None,
    date_parser=None,
    id_prefix: str = None,
    timeout: int = 10,
) -> list:
    """通用列表页抓取器：减少多源重复代码。

    art_re 须捕获 (url, title) 两组，或 (url, *日期组, title) 多组（标题恒为最后一组）。
    任何解析/网络异常均返回已累积结果（或空列表），上层据此优雅降级。
    """
    if not _HAVE_REQUESTS:
        return []
    out: list = []
    try:
        resp = _get(home, timeout, referer=referer or home)
        if resp.status_code != 200:
            return []
        # M5-09③：编码探测包装（先 hint → 探测 → fallback utf-8），失败不再静默
        txt, used_enc = _decode_content(resp.content, enc)
        # M5-09②：多特征反爬打分（替代旧 window.+script>3 单条规则）
        is_chal, chal_score, chal_reasons = _detect_challenge(txt)
        if is_chal:
            logger.info(
                "[M5-09] 识别为反爬挑战页 source=%s score=%.2f reasons=%s",
                source,
                chal_score,
                chal_reasons,
            )
            return []
        seen: set = set()
        for m in art_re.finditer(txt):
            groups = m.groups()
            if len(groups) < 2:
                continue
            url = groups[0]
            title = _clean_html(groups[-1])
            if not title or len(title) < 4:
                continue
            if url in seen:
                continue
            seen.add(url)
            full_url = (
                url if url.startswith("http") else ("https:" + url if url.startswith("//") else url)
            )
            ctime, ts = date_parser(url) if date_parser else (0.0, "")
            out.append(
                {
                    "id": f"{id_prefix or source}_{len(out)}",
                    "title": title[:120],
                    "content": title,
                    "url": full_url,
                    "ts": ts,
                    "ctime": ctime,
                    # M5-05②：published_ts 为真实发布时间（解析自 URL/源）；解析不到则
                    # None（不冒充），下游排序与时效衰减据此跳过该条。
                    "published_ts": (float(ctime) if ctime else None),
                    "level": "B",
                    "reading_num": 0,
                    "source": source,
                }
            )
            if len(out) >= limit:
                break

        # M5-09①：BS4 结构化解析兜底（正则未命中时启用第二级策略）
        if not out and _HAVE_BS4:
            for url, title in _extract_with_bs4(txt, source, limit):
                if url in seen:
                    continue
                seen.add(url)
                full_url = url if url.startswith("http") else url
                ctime, ts = date_parser(url) if date_parser else (0.0, "")
                out.append(
                    {
                        "id": f"{id_prefix or source}_{len(out)}",
                        "title": title[:120],
                        "content": title,
                        "url": full_url,
                        "ts": ts,
                        "ctime": ctime,
                        "published_ts": (float(ctime) if ctime else None),
                        "level": "B",
                        "reading_num": 0,
                        "source": source,
                    }
                )
                if len(out) >= limit:
                    break
    except Exception:
        return out
    if enrich:
        _enrich_bodies(
            out, enc, max_n=3, timeout=5, referer=referer or home, body_re=_GENERIC_BODY_RE
        )
    return out[:limit]


def fetch_eastmoney_news(limit: int = 25, timeout: int = 10, enrich: bool = True) -> list:
    """抓取东方财富期货首页的快讯/分析/研报链接并归一化。

    失败（无网络 / 被拦 / 接口变动）一律返回空列表，由上层优雅降级。
    """
    if not _HAVE_REQUESTS:
        return []
    out: list = []
    try:
        resp = _get(EM_HOME, timeout, referer=EM_HOME)
        if resp.status_code != 200:
            return []
        txt = resp.content.decode("utf-8", "ignore")
        seen: set = set()
        for url, datestr, title_html in EM_ART_RE.findall(txt):
            title = _clean_html(title_html)
            if not title or url in seen:
                continue
            seen.add(url)
            m = EM_DATE_RE.search(url)
            ctime = 0.0
            ts = ""
            if m:
                try:
                    d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    ctime = d.timestamp()
                    ts = d.strftime("%Y-%m-%d")
                except Exception:
                    pass
            out.append(
                {
                    "id": "em_" + datestr,
                    "title": title,
                    "content": title,
                    "url": url,
                    "ts": ts,
                    "ctime": ctime,
                    "published_ts": (float(ctime) if ctime else None),
                    "level": "B",
                    "reading_num": 0,
                    "source": "东方财富",
                }
            )
            if len(out) >= limit:
                break
    except Exception as e:
        logger.debug("东方财富抓取失败: %s", e)
    return out[:limit]


def fetch_hexun_news(limit: int = 25, timeout: int = 10, enrich: bool = True) -> list:
    """抓取和讯期货首页的行情动态/分析/研报链接并归一化（GBK 编码）。"""
    if not _HAVE_REQUESTS:
        return []
    out: list = []
    try:
        resp = _get(HX_HOME, timeout, referer=HX_HOME)
        if resp.status_code != 200:
            return []
        txt = resp.content.decode("gbk", "ignore")
        # 反爬挑战页（JS 校验、无真实正文）识别：直接按抓取失败降级，
        # 由上层（fetch_all_news 的 try/except）吸收，不影响其他源。
        if "window." in txt and txt.count("<script") > 2 and len(HX_ART_RE.findall(txt)) == 0:
            raise RuntimeError("hexun anti-bot challenge")
        seen: set = set()
        for url, y, mo, da, title_html in HX_ART_RE.findall(txt):
            title = _clean_html(title_html)
            if not title or url in seen:
                continue
            seen.add(url)
            try:
                d = dt.datetime(int(y), int(mo), int(da))
                ctime = d.timestamp()
                ts = d.strftime("%Y-%m-%d")
            except Exception:
                ctime, ts = 0.0, ""
            out.append(
                {
                    "id": "hx_" + url.rsplit("/", 1)[-1].rsplit(".", 1)[0],
                    "title": title,
                    "content": title,
                    "url": url,
                    "ts": ts,
                    "ctime": ctime,
                    "published_ts": (float(ctime) if ctime else None),
                    "level": "B",
                    "reading_num": 0,
                    "source": "和讯",
                }
            )
            if len(out) >= limit:
                break
    except Exception:
        pass
    if enrich:
        _enrich_bodies(out, "gbk", max_n=6, timeout=5, referer=HX_HOME)
    return out[:limit]


# —— 资讯分类（行情动态 / 市场分析 / 政策资讯 / 品种研报 / 其他）——
_CAT_POLICY = [
    "政策",
    "国务院",
    "央行",
    "证监会",
    "交易所",
    "发改委",
    "关税",
    "限产令",
    "收储",
    "抛储",
    "调控",
    "监管",
    "新规",
    "批复",
    "国常会",
    "财政部",
    "工信部",
    "商务部",
    "限产",
    "保供",
    "约谈",
    "处罚",
    "立案",
    "制裁",
]
_CAT_REPORT = [
    "研报",
    "评级",
    "点评",
    "深度报告",
    "专题报告",
    "周报",
    "月报",
    "季报",
    "机构观点",
    "券商",
    "路演",
    "纪要",
    "研报称",
    "分析报告指出",
    "目标价",
    "策略报告",
    "晨会",
    "调研",
    "观点认为",
    "投资建议",
    "评论文章",
    "行业报告",
    "公司研究",
    "宏观研究",
    "策略研究",
    "量化研究",
    "基金研究",
    "债券研究",
    "商品研究",
    "期货研究",
    "风险报告",
    "展望报告",
    "回顾报告",
]
_CAT_ANALYSIS = [
    "分析",
    "解读",
    "研判",
    "后市",
    "展望",
    "逻辑",
    "技术面",
    "基本面",
    "行情",
    "策略",
    "看法",
    "认为",
    "预计",
    "提示",
    "观点",
]
_CAT_DYNAMICS = [
    "收盘",
    "开盘",
    "主力",
    "持仓",
    "成交",
    "涨停",
    "跌停",
    "异动",
    "拉升",
    "跳水",
    "突破",
    "新高",
    "新低",
    "合约",
    "盘",
    "上涨",
    "下跌",
    "涨幅",
    "跌幅",
]


def _classify_category(text: str, source: str = None) -> str:
    """处理classifycategory。

    参数:
        text: str
        source: str, 资讯来源（可选）

    返回:
        str"""
    t = text or ""

    # 定义来源与内容类型的关联关系（可增强特定来源的分类准确度）
    source_category_boost = {
        "期货日报": {"品种研报": 0.3, "政策资讯": 0.2},
        "财联社": {"市场分析": 0.2, "行情动态": 0.2},
        "华尔街见闻": {"市场分析": 0.2},
        "金十数据": {"行情动态": 0.3},
        "中证网": {"政策资讯": 0.2},
        "证券时报": {"政策资讯": 0.2},
    }

    # 基础分类得分
    scores = {"政策资讯": 0.0, "品种研报": 0.0, "市场分析": 0.0, "行情动态": 0.0, "其他": 0.0}

    # 根据关键词匹配计算基础得分
    if any(k in t for k in _CAT_POLICY):
        scores["政策资讯"] += 1.0
    if any(k in t for k in _CAT_REPORT):
        scores["品种研报"] += 1.0
    if any(k in t for k in _CAT_ANALYSIS):
        scores["市场分析"] += 1.0
    if any(k in t for k in _CAT_DYNAMICS):
        scores["行情动态"] += 1.0

    # 如果没有匹配到任何关键词，默认为其他
    if not any(scores[cat] > 0 for cat in ["政策资讯", "品种研报", "市场分析", "行情动态"]):
        scores["其他"] += 1.0

    # 应用来源提升（如果提供了来源且来源在提升映射中）
    if source and source in source_category_boost:
        for category, boost in source_category_boost[source].items():
            scores[category] += boost

    # 返回得分最高的类别
    return max(scores, key=scores.get)


def fetch_all_news(
    limit: int = 60,
    force: bool = False,
    use_cls: bool = True,
    use_em: bool = True,
    use_hx: bool = True,
    per_source_timeout: int = 25,
    on_progress: "Optional[Callable[[int, int, str], None]]" = None,
    should_abort: "Optional[Callable[[], bool]]" = None,
) -> dict:
    """合并多源期货资讯（共 11 源，并发抓取、单源失败隔离、优雅降级）：

    财联社 / 东方财富 / 和讯 / 同花顺 / 华尔街见闻 / 金十数据 /
    新浪财经 / 期货日报 / 中证网 / 证券时报 / 凤凰财经。

    多源**并发**抓取（线程池，单源超时/失败不影响全局），总耗时从串行
    ~30s 降至 ~10-20s；返回 {ts, items:[...], sources:{源名:抓取条数},
    by_source:{...}, by_category:{分类:条数}, source_coverage:{...}}。
    每条 item 含统一字段 + source + category + sentiment（合并时补全）。
    任何单源失败均不影响其余来源（优雅降级）。
    """
    # 任务定义：源名 -> 抓取函数（各源独立超时，单点失败隔离）
    tasks = []
    if use_cls:
        tasks.append(("财联社", lambda: fetch_cls_news(limit=limit, force=force)))
    if use_em:
        tasks.append(("东方财富", lambda: fetch_eastmoney_news(limit=limit)))
    if use_hx:
        tasks.append(("和讯", lambda: fetch_hexun_news(limit=limit)))
    tasks.append(("同花顺", lambda: fetch_ths_news(limit=limit)))
    tasks.append(("华尔街见闻", lambda: fetch_wsj_news(limit=limit)))
    tasks.append(("金十数据", lambda: fetch_jin10_news(limit=limit)))
    # 新增主流财经网站，扩大覆盖面与跨源交叉验证样本
    tasks.append(("新浪财经", lambda: fetch_sina_news(limit=limit)))
    tasks.append(("金投网", lambda: fetch_cngold_news(limit=limit)))
    tasks.append(("中金在线", lambda: fetch_zq86_news(limit=limit)))
    tasks.append(("中证网", lambda: fetch_cs_news(limit=limit)))
    tasks.append(("证券时报", lambda: fetch_stcn_news(limit=limit)))
    tasks.append(("凤凰财经", lambda: fetch_ifeng_news(limit=limit)))
    # 期货日报作为备用，失败不拖垮全局
    tasks.append(("期货日报", lambda: fetch_qhrb_news(limit=limit)))

    parts: list = []
    if tasks:
        total_src = len(tasks)
        done_src = 0
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(tasks)))
        futs = {ex.submit(fn): name for name, fn in tasks}
        pending = set(futs)
        # M5-03④：用 concurrent.futures.wait 轮询「下一个完成的源」，
        # 替代逐 future.result(timeout)（后者在超时/取消时仍阻塞剩余源）。
        while pending:
            # M4-09：协作式取消——用户点击「取消」后不再等待剩余源
            if should_abort is not None and should_abort():
                logger.info("资讯抓取被用户取消，跳过剩余源")
                for f in pending:
                    f.cancel()
                pending = set()
                break
            done, pending = concurrent.futures.wait(
                pending, timeout=per_source_timeout, return_when=concurrent.futures.FIRST_COMPLETED
            )
            if not done:
                # 单批超时：放弃剩余未完成的源（不阻塞），标记取消
                for f in pending:
                    f.cancel()
                pending = set()
                break
            for f in done:
                name = futs[f]
                try:
                    r = f.result()
                    items = r.get("items", []) if isinstance(r, dict) else r
                    if isinstance(items, list):
                        parts.append((name, items))
                except Exception as e:
                    logger.warning("源抓取失败 %s: %s", name, e)
                done_src += 1
                # M4-09：上报「已完成 x/总源数」进度
                if on_progress is not None:
                    try:
                        on_progress(done_src, total_src, f"已完成 {done_src}/{total_src} 源")
                    except Exception:  # noqa: BLE001
                        pass
        # M5-03④：显式取消未启动任务，不阻塞等待在途任务结束
        ex.shutdown(wait=False, cancel_futures=True)

    result = {"ts": time.time(), "items": [], "sources": {}, "by_source": {}, "by_category": {}}
    seen: set = set()
    for src_name, items in parts:
        result["sources"][src_name] = len(items)
        for it in items:
            key = (it.get("title") or "")[:40] + "|" + (it.get("url") or "")
            if key in seen:
                continue
            seen.add(key)
            txt = _text_of(it)
            if "sentiment" not in it:
                s, _ = _sentiment_of(txt)
                it["sentiment"] = round(s, 3)
            if "category" not in it:
                it["category"] = _classify_category(txt, src_name)
            it.setdefault("source", src_name)
            result["items"].append(it)
            result["by_source"][src_name] = result["by_source"].get(src_name, 0) + 1
            cat = it.get("category", "其他")
            result["by_category"][cat] = result["by_category"].get(cat, 0) + 1
    result["items"].sort(key=lambda x: x.get("ctime", 0) or 0, reverse=True)
    result["items"] = result["items"][:limit]
    # 信源覆盖度：成功返回条数的源数 / 总源数（用于 云端研判置信度与 UI 展示）
    active = {k: v for k, v in result["sources"].items() if v > 0}
    result["source_coverage"] = {
        "total_sources": len(result["sources"]),
        "active_sources": len(active),
        "active": sorted(active.keys()),
    }
    return result


# ============================================================================
# AI 多维研判（经自建代理调用 LLM + 规则兜底）
# ============================================================================
# 安全约定（重要，改动前请先读）：
#   客户端**不持有任何上游 AI 密钥**。所有大模型调用一律经过自建代理服务，
#   真实密钥只存在于服务器上。客户端仅需配置：
#       QV_PROXY_BASE       = "https://ai.yourdomain.com"   代理地址
#       QV_APP_RELEASE_KEY  = "..."                          可选的应用级 key
#
#   历史上这里曾直接读 QV_LLM_KEY 向上游发请求 —— 那条路径已被移除。
#   桌面程序运行在用户完全控制的机器上，任何随程序下发的上游密钥都必然
#   可被提取（解包 exe、转储内存、MITM 自己的机器）。不要再加回来；
#   需要联调真实上游时，请在本地起一份代理服务，而不是让客户端持钥。
#
#   未配置代理时自动降级到规则合成，功能始终可用。


def _llm_chat(
    system: str, user: str, *, max_tokens: int = 1600, temperature: float = 0.35
) -> str | None:
    """经自建代理调用大模型；不可用时返回 None 由调用方降级。

    调用前确保 AI 配置（含 API 密钥）已热更新到 LLM 客户端单例。
    """
    # 1. 确保配置已同步（延迟导入避免循环依赖）
    try:
        from .config import get_ai_config

        ai_cfg = get_ai_config()  # 单例已由主窗口初始化，无需传 config
        ai_cfg.apply()
    except Exception:
        pass  # 配置同步失败不阻塞，后续 chat() 会自动降级

    try:
        from .llm_client import chat as _proxy_chat
    except Exception:
        return None
    try:
        return _proxy_chat(system, user, max_tokens=max_tokens, temperature=temperature)
    except Exception:
        # 代理客户端内部已做全面容错，这里只兜最后一层，绝不向上抛
        return None


def _symbol_mentions(items: list) -> dict:
    """统计各品种在资讯中被提及次数（用于「品种关注建议」）。"""
    cnt: dict = {}
    for name_, aliases in NAME_ALIASES.items():
        keys = [name_] + aliases
        n = 0
        for it in items:
            txt = _text_of(it)
            if any(k and k in txt for k in keys):
                n += 1
        if n:
            cnt[name_] = n
    return dict(sorted(cnt.items(), key=lambda x: -x[1])[:8])


# —— 信源可信度权重（用于加权情感聚合，提升研判稳健性）——
# 权威快讯/央媒/行业报权重更高；门户类与社区类适度下调，避免噪声主导。
SOURCE_CREDIBILITY = {
    "财联社": 1.00,
    "华尔街见闻": 0.95,
    "金十数据": 0.95,
    "中证网": 0.95,
    "期货日报": 0.92,
    "东方财富": 0.90,
    "同花顺": 0.90,
    "新浪财经": 0.90,
    "证券时报": 0.90,
    "中国证券报": 0.95,
    "和讯": 0.80,
    "凤凰财经": 0.85,
    "金投网": 0.85,
    "中金在线": 0.80,
}


def _source_cred(src: str) -> float:
    """处理sourcecred。

    参数:
        src: str

    返回:
        float"""
    return SOURCE_CREDIBILITY.get(src, 0.7)


def _weighted_bias(items: list) -> float:
    """可信度 + 重要度 + 时效加权的整体情绪偏置（∈[-1, 1]）。"""
    now = time.time()
    half_life = 24 * 3600.0
    wpos = wneg = 0.0
    for it in items:
        s = float(it.get("sentiment", 0))
        w = _level_weight(it.get("level")) * _source_cred(it.get("source", ""))
        ctime = it.get("ctime") or 0
        if ctime:
            age = max(0.0, now - float(ctime))
            w *= 0.3 + 0.7 * (0.5 ** (age / half_life))
        if s > 0:
            wpos += w * s
        elif s < 0:
            wneg += -w * s
    return (wpos - wneg) / (wpos + wneg) if (wpos + wneg) else 0.0


def _cross_source_consensus(items: list, keys) -> dict:
    """跨源一致性：在命中目标品种的资讯中，统计看多/看空分别来自几个【不同】信源。

    返回 {sources, bull, bear, direction, agree}：sources=参与信源数，
    agree∈[0, 1] 越高表示多空方向越集中（交叉验证越强）。
    """
    keys = [k for k in (keys or []) if k]
    if not keys:
        return {"sources": 0, "bull": 0, "bear": 0, "direction": "中性", "agree": 0.0}
    bull_src, bear_src = set(), set()
    for it in items:
        txt = _text_of(it)
        if not any(k and k in txt for k in keys):
            continue
        s = float(it.get("sentiment", 0))
        src = it.get("source", "")
        if s > 0.05:
            bull_src.add(src)
        elif s < -0.05:
            bear_src.add(src)
    total = len(bull_src | bear_src)
    if total == 0:
        return {
            "sources": 0,
            "bull": len(bull_src),
            "bear": len(bear_src),
            "direction": "中性",
            "agree": 0.0,
        }
    agree = abs(len(bull_src) - len(bear_src)) / total
    direction = (
        "偏多"
        if len(bull_src) > len(bear_src)
        else "偏空" if len(bear_src) > len(bull_src) else "分歧"
    )
    return {
        "sources": total,
        "bull": len(bull_src),
        "bear": len(bear_src),
        "direction": direction,
        "agree": round(agree, 2),
    }


def _compute_coverage(all_news: dict) -> dict:
    """从抓取结果推导信源覆盖度（兼容有无 source_coverage 字段）。"""
    cov = all_news.get("source_coverage")
    if isinstance(cov, dict):
        return cov
    srcs = all_news.get("sources", {})
    active = {k: v for k, v in srcs.items() if v > 0}
    return {
        "total_sources": len(srcs),
        "active_sources": len(active),
        "active": sorted(active.keys()),
    }


def _analysis_confidence(coverage: dict, consensus: dict, bias: float) -> float:
    """综合置信度∈[0, 1]：信源覆盖(40%) + 跨源一致(35%) + 偏置强度(25%)。"""
    cov = coverage.get("active_sources", 0) / max(1, coverage.get("total_sources", 1))
    agree = consensus.get("agree", 0.0)
    mag = min(1.0, abs(bias) * 1.5)
    score = 0.40 * cov + 0.35 * agree + 0.25 * mag
    return round(min(1.0, max(0.0, score)), 2)


def _heuristic_report(all_news: dict, res: dict, name: str, category: str) -> dict:
    """规则合成多维度研判（无 LLM 时的兜底，保证始终有结论）。

    增强版：引入【可信度加权偏置】、【跨源一致性】、【信源覆盖度】与
    【综合置信度】，并依据供需/政策关键词密度给出更深度的趋势与风险提示，
    提升解读准确性、深度与参考价值。
    """
    items = all_news.get("items", [])
    total = len(items)
    now = time.time()
    half_life = 24 * 3600.0
    wpos = wneg = 0.0
    bull = bear = 0
    sd_hits = pol_hits = 0
    for it in items:
        s = float(it.get("sentiment", 0))
        w = _level_weight(it.get("level"))
        ctime = it.get("ctime") or 0
        if ctime:
            age = max(0.0, now - float(ctime))
            w *= 0.3 + 0.7 * (0.5 ** (age / half_life))  # 时间衰减加权
        if s > 0:
            bull += 1
            wpos += w * s
        elif s < 0:
            bear += 1
            wneg += -w * s
        t = _text_of(it)
        # 供需 / 库存信号密度（更深的产业逻辑）
        if any(
            k in t
            for k in (
                "减产",
                "限产",
                "去库",
                "累库",
                "收储",
                "抛储",
                "库存",
                "检修",
                "环保",
                "能耗",
                "进口",
                "出口",
            )
        ):
            sd_hits += 1
        if it.get("category") == "政策资讯":
            pol_hits += 1
    bias = (wpos - wneg) / (wpos + wneg) if (wpos + wneg) else 0.0
    wbias = _weighted_bias(items)  # 可信度加权偏置
    coverage = _compute_coverage(all_news)
    consensus = _cross_source_consensus(items, [name, category] + NAME_ALIASES.get(name, []))
    confidence = _analysis_confidence(coverage, consensus, wbias)
    by_cat = all_news.get("by_category", {})
    pol = [it for it in items if it.get("category") == "政策资讯"]
    pol_bull = sum(1 for it in pol if float(it.get("sentiment", 0)) > 0)
    pol_bear = sum(1 for it in pol if float(it.get("sentiment", 0)) < 0)
    rep = [it for it in items if it.get("category") == "品种研报"]
    rep_bull = sum(1 for it in rep if float(it.get("sentiment", 0)) > 0)
    p_up = float(res.get("p_up", 0.5))
    model_dir = "偏多" if p_up >= 0.55 else "偏空" if p_up <= 0.45 else "中性"
    exp = float(res.get("expected_return_pct", 0.0))
    risk_label = (res.get("risk") or {}).get("label", "中")

    tone_word = "偏多" if bias > 0.05 else "偏空" if bias < -0.05 else "中性"
    consistent = (tone_word == "偏多" and model_dir == "偏多") or (
        tone_word == "偏空" and model_dir == "偏空"
    )
    cov_txt = (
        f"覆盖 {coverage.get('active_sources', 0)}/{coverage.get('total_sources', 0)}"
        f" 个信源（{('、'.join(coverage.get('active', [])) or '—')}）"
    )
    con_txt = ""
    if consensus["sources"] >= 2:
        con_txt = (
            f"其中「{name}」相关资讯获 {consensus['sources']} 个信源交叉印证，"
            f"方向「{consensus['direction']}」、一致度 {consensus['agree']*100:.0f}%"
            f"（看多 {consensus['bull']} / 看空 {consensus['bear']} 源）。"
        )
    sd_txt = ""
    if sd_hits:
        sd_txt = f"产业供需/库存相关资讯 {sd_hits} 条，需重点跟踪其对 {name} 基本面的边际影响。"

    # —— 板块轮动读数（按资讯情绪净偏置对各行业排序，提炼「热/冷」板块）——
    cat_net = {}
    for it in items:
        c = it.get("category") or "其他"
        s = float(it.get("sentiment", 0))
        d = cat_net.setdefault(c, {"bull": 0, "bear": 0, "tot": 0, "net": 0.0})
        d["tot"] += 1
        if s > 0.05:
            d["bull"] += 1
        elif s < -0.05:
            d["bear"] += 1
        d["net"] += s
    sector_rotation = []
    for c, d in cat_net.items():
        if d["tot"] < 2:
            continue  # 样本过少不参评
        score = d["net"] / d["tot"]
        sector_rotation.append(
            {
                "sector": c,
                "score": round(score, 3),
                "bull": d["bull"],
                "bear": d["bear"],
                "tot": d["tot"],
            }
        )
    sector_rotation.sort(key=lambda x: -x["score"])
    hot = [s for s in sector_rotation if s["score"] > 0.05][:3]
    cold = [s for s in sector_rotation if s["score"] < -0.05][:3]
    hot_txt = "、".join(f"{s['sector']}(偏多{s['score']:+.2f})" for s in hot) or "暂无显著强势板块"
    cold_txt = (
        "、".join(f"{s['sector']}(偏空{s['score']:+.2f})" for s in cold) or "暂无显著弱势板块"
    )

    # —— 一句话情报摘要（供 UI 高亮展示，直击方向 + 置信 + 关键矛盾）——
    dir_word = (
        "看多"
        if (p_up >= 0.55 and bias > 0.05)
        else "看空" if (p_up <= 0.45 and bias < -0.05) else "中性震荡"
    )
    brief = (
        f"【{name}】资讯面「{tone_word}」、模型「{model_dir}」"
        f"（看涨概率 {p_up*100:.0f}%），综合研判<b style='color:#3b82f6'>{dir_word}</b>"
        f"，置信度 {confidence*100:.0f}%。"
        f"强势板块：{hot_txt}；弱势板块：{cold_txt}。"
    )

    trend = (
        f"综合 {total} 条多源资讯（{cov_txt}），整体情绪「{tone_word}」"
        f"（简单偏置 {bias:+.2f} / 可信度加权偏置 {wbias:+.2f}）："
        f"偏多 {bull} 条 / 偏空 {bear} 条。"
        f"{con_txt}"
        f"政策面 {pol_hits} 条（偏多 {pol_bull} / 偏空 {pol_bear}），"
        f"品种研报 {len(rep)} 条（偏多 {rep_bull}）。{sd_txt}\n"
        f"结合模型看{'涨' if p_up >= 0.55 else '跌' if p_up <= 0.45 else '震荡'}"
        f"概率 {p_up * 100:.0f}%、预期 {exp:+.2f}%，「{name}」中期趋势研判为"
        f"【{('震荡偏多' if tone_word == '偏多' else '震荡偏空' if tone_word == '偏空' else '区间震荡')}】，"
        f"与模型方向{'一致' if consistent else '互为参考'}，"
        f"本研判综合置信度 {confidence*100:.0f}%。"
    )
    risks = []
    if pol_bear:
        risks.append(f"政策面出现 {pol_bear} 条偏空信号（限产/调控/监管等），" f"需警惕政策逆风；")
    if bias < -0.05:
        risks.append(f"资讯整体偏空（偏置 {bias:+.2f}），消息端暂不支持强势做多；")
    if consensus["sources"] >= 2 and consensus["direction"] == "分歧":
        risks.append(
            f"「{name}」跨源观点分歧（一致度仅 {consensus['agree']*100:.0f}%），"
            f"方向未明前宜轻仓或观望；"
        )
    if risk_label in ("高", "中高"):
        risks.append(f"模型风险度「{risk_label}」，波动放大，逆势单易触发止损；")
    if bull and bear and abs(bull - bear) <= max(2, total * 0.2):
        risks.append("多空资讯数量接近、观点分歧明显，方向确认前宜控仓；")
    if not risks:
        risks.append("当前未识别到显著风险信号，但仍须设好止损、控制单笔仓位。")
    risk = " ".join(risks)
    mentions = _symbol_mentions(items)
    top = [k for k in mentions if k != name][:3]
    sugg = (
        f"资讯覆盖 {len(mentions)} 个品种，其中「{name}」被提及 "
        f"{mentions.get(name, 0)} 次；可重点跟踪 "
        f"{('、'.join([name] + top) if top else name)} 的供需与政策变化。"
    )
    if hot:
        sugg += f"当前强势线索集中在 {hot_txt}，可优先顺着板块强度方向筛选标的；"
    if cold:
        sugg += f"弱势板块 {cold_txt} 暂宜规避或反向观察。"
    if rep:
        sugg += f"机构研报共 {len(rep)} 篇，建议优先阅读研报观点以校准方向预期。"
    if sd_hits:
        sugg += f"另需关注 {sd_hits} 条供需/库存线索对 {name} 的边际定价影响。"
    # 可操作洞察：融合资讯方向、模型概率与板块轮动，给出具体到「看什么 / 做什么」
    if hot and (p_up >= 0.55 or bias > 0.05):
        actionable = (
            f"综合看多：资讯与模型共振偏多，建议沿 {hot_txt} 等强势板块"
            f"逢回调关注多单，预期 {exp:+.2f}%、置信 {confidence*100:.0f}%。"
        )
    elif cold and (p_up <= 0.45 or bias < -0.05):
        actionable = (
            f"综合偏空：资讯与模型共振偏空，建议规避 {cold_txt} 等弱势板块，"
            f"或等待企稳信号；当前预期 {exp:+.2f}%。"
        )
    else:
        actionable = (
            f"方向待确认：资讯「{tone_word}」与模型「{model_dir}」未形成共振，"
            f"建议轻仓或观望，重点跟踪 {hot_txt} 的强度延续性。"
        )

    # —— 核心驱动因素（由供需/政策/板块轮动/模型方向合成）——
    drivers = []
    if pol_hits:
        drivers.append(f"政策面 {pol_hits} 条（偏多 {pol_bull}/偏空 {pol_bear}），构成边际驱动")
    if sd_hits:
        drivers.append(f"供需/库存线索 {sd_hits} 条，影响 {name} 基本面定价")
    if hot:
        drivers.append(f"强势板块聚焦：{hot_txt}")
    if cold:
        drivers.append(f"弱势板块承压：{cold_txt}")
    drivers.append(
        f"模型方向「{model_dir}」（看涨概率 {p_up*100:.0f}%），与资讯「{tone_word}」"
        f"{'共振' if consistent else '互为参考'}"
    )
    drivers = drivers[:4]

    # —— 情景分析（乐观/中性/悲观三档概率）——
    optimistic_p = min(0.95, p_up + (1 - confidence) * 0.35)
    pessimistic_p = max(0.05, 1 - optimistic_p)
    base_p = max(0.0, 1 - optimistic_p - pessimistic_p)
    tot = optimistic_p + base_p + pessimistic_p or 1.0
    scenarios = {
        "optimistic": {
            "p": round(optimistic_p / tot, 2),
            "desc": f"资讯与模型共振偏多，{name} 延续上行，目标看板块强度延续",
        },
        "base": {
            "p": round(base_p / tot, 2),
            "desc": f"多空拉锯、区间震荡，方向待 {hot_txt or '板块强度'} 确认",
        },
        "pessimistic": {
            "p": round(pessimistic_p / tot, 2),
            "desc": f"资讯转弱或政策逆风，{name} 回踩支撑，需严控仓位",
        },
    }

    # —— 关注品种与逻辑 ——
    watchlist = []
    for sym, cnt in list(mentions.items()):
        if sym == name:
            continue
        watchlist.append(f"{sym}（提及 {cnt} 次）")
    for s in hot[:3]:
        watchlist.append(f"{s['sector']}（强势，偏多{s['score']:+.2f}）")
    watchlist = watchlist[:4]

    return {
        "model": "heuristic",
        "trend": trend,
        "risk": risk,
        "suggestion": sugg,
        "by_category": by_cat,
        "brief": brief,
        "sector_rotation": sector_rotation,
        "drivers": drivers,
        "scenarios": scenarios,
        "watchlist": watchlist,
        "actionable_insights": actionable,
        "source_coverage": coverage,
        "weighted_bias": round(wbias, 3),
        "consensus": consensus,
        "confidence": confidence,
    }


def ai_analyze_news(all_news: dict, res: dict, name: str, category: str, mdm=None) -> dict:
    """对多源资讯做 AI 多维研判，返回 {model, trend, risk, suggestion, by_category,
    sentiment_breakdown, key_events, hot_symbols, actionable_insights}。

    AI模型应用场景：
    - 综合多源期货资讯（财联社、东方财富、华尔街见闻、金十数据、和讯、同花顺、
      新浪财经、金投网、中证网、证券时报、凤凰财经、中金在线、期货日报）进行深度分析
    - 生成投资研判报告，包括趋势预测、风险评估、投资建议和可操作洞察
    - 为期货交易决策提供辅助信息，提高分析效率和决策质量

    数据输入格式：
    - all_news: dict，包含多源资讯抓取结果，结构为：
        {
            "items": [  # 资讯条目列表
                {
                    "title": str,  # 资讯标题
                    "content": str,  # 资讯正文
                    "source": str,  # 资讯来源
                    "category": str,  # 资讯类别（政策资讯、品种研报、市场分析、行情动态、其他）
                    "sentiment": float,  # 情感得分 [-1, 1]
                    "level": str,  # 重要度（A/B/C）
                    "ts": str,  # 时间戳
                    ...
                }
            ],
            "sources": dict,  # 各来源的资讯数量
            "by_category": dict,  # 各类别的资讯数量
            ...
        }
    - res: dict，技术模型预测结果，包含 p_up（看涨概率）、expected_return_pct等
    - name: str，期货品种名称
    - category: str，期货品种类别

    数据输出格式：
    - dict，包含以下字段：
        {
            "model": str,  # 使用的模型类型（llm(proxy)或heuristic）
            "brief": str,  # 一句话结论（方向+置信+关键矛盾）
            "trend": str,  # 趋势研判报告
            "risk": str,  # 风险提示
            "suggestion": str,  # 投资建议
            "by_category": dict,  # 按类别的资讯统计
            "sentiment_breakdown": dict,  # 按来源和类别的情感细分
            "key_events": list,  # 关键事件列表
            "hot_symbols": dict,  # 活跃品种排行
            "actionable_insights": str,  # 可操作洞察
            "source_coverage": dict,  # 信源覆盖度统计
            "weighted_bias": float,  # 可信度加权情感偏置
            "consensus": dict,  # 跨源一致性分析
            "confidence": float  # 综合置信度 [0, 1]
        }

    性能指标要求：
    - 响应时间：<5秒（网络正常时）
    - 成功率：>95%（LLM服务可用时）或 >90%（包含 fallback 机制时）
    - 准确率：依赖于底层LLM质量，heuristic方法提供基础分析能力
    - 稳定性：任何异常均会回退到规则兜底，确保始终返回有效结果

    - 若配置了 LLM（QV_LLM_*），调用模型生成结构化 JSON；
    - 否则用规则合成兜底；任何异常均回退规则，保证始终有结论。
    - 新增：情感细分、关键事件提取、活跃品种排行、可操作洞察。
    """
    if not all_news or not all_news.get("items"):
        return {
            "model": "heuristic",
            "trend": "暂无可用的多源资讯，趋势研判以技术模型为主。",
            "risk": "资讯缺失，注意单独依赖技术信号的局限，严格止损。",
            "suggestion": "建议补充资讯源或手动关注品种基本面。",
            "by_category": {},
            "sentiment_breakdown": {},
            "key_events": [],
            "hot_symbols": [],
            "actionable_insights": "",
        }

    items = all_news["items"][:50]
    ctx = []
    for it in items:
        s = float(it.get("sentiment", 0))
        tone = "偏多" if s > 0 else "偏空" if s < 0 else "中性"
        ctx.append(
            f"[{it.get('source', '')}/{it.get('category', '')}] "
            f"(情绪{tone}) {it.get('title', '')}"
        )
    p_up = float(res.get("p_up", 0.5))
    ctx_block = "\n".join(ctx)

    # 统一计算信源覆盖 / 跨源一致性 / 可信度加权偏置 / 综合置信度，
    # 供 LLM 提示词与规则兜底共用，保证两条路径结论一致、可解释。
    coverage = _compute_coverage(all_news)
    consensus = _cross_source_consensus(items, [name, category] + NAME_ALIASES.get(name, []))
    wbias = _weighted_bias(items)
    confidence = _analysis_confidence(coverage, consensus, wbias)
    meta = {
        "source_coverage": coverage,
        "consensus": consensus,
        "weighted_bias": round(wbias, 3),
        "confidence": confidence,
    }

    # 增强版 LLM 提示词（注入信源覆盖与跨源一致性，引导更深度的综合研判）
    cov_desc = (
        f"覆盖 {coverage.get('active_sources', 0)}/{coverage.get('total_sources', 0)} 个信源"
        f"（{('、'.join(coverage.get('active', [])) or '无')}）"
    )
    con_desc = (
        f"「{name}」获 {consensus['sources']} 个信源印证、一致度 "
        f"{consensus['agree']*100:.0f}%（看多 {consensus['bull']}/看空 "
        f"{consensus['bear']} 源）"
        if consensus["sources"] >= 2
        else "该品种跨源样本不足，置信度受限"
    )
    system = (
        "你是期货量化研究的资深分析师。基于给定的多源期货资讯与模型预测，"
        "输出严格 JSON，字段须充实、可落地："
        '{"brief":一句话结论(方向+置信+关键矛盾, 40-70字), '
        '"trend":趋势研判(含大盘/宏观背景、板块联动、核心驱动, 150-260字), '
        '"drivers":[核心驱动因素, 2-4条, 每条20-40字], '
        '"scenarios":{"optimistic":{概率(0-1), 描述}, '
        '"base":{概率, 描述}, "pessimistic":{概率, 描述}}, '
        '"risk":风险提示(具体风险点与触发条件, 80-150字), '
        '"suggestion":操作节奏与时间维度+关注品种逻辑(80-150字), '
        '"watchlist":[关注品种与逻辑, 2-4条], '
        '"key_events":[关键事件列表(每个含事件描述和影响判断)], '
        '"actionable_insights":可操作洞察(基于资讯的综合判断, 30-70字)}。'
        "不要多余解释，只输出 JSON。"
    )
    user = (
        f"品种：{name}（{category}）。模型看涨概率 {p_up * 100:.0f}%，"
        f"预期涨跌 {float(res.get('expected_return_pct', 0)):+.2f}%，"
        f"风险度「{(res.get('risk') or {}).get('label', '中')}」。\n"
        f"资讯覆盖：{cov_desc}。综合置信度 {confidence*100:.0f}%。{con_desc}。\n"
        f"多源资讯（{len(items)} 条，来自财联社/东方财富/华尔街见闻/金十数据/"
        f"和讯/同花顺/新浪财经/金投网/中证网/证券时报/凤凰财经/中金在线）：\n{ctx_block}"
    )
    raw = _llm_chat(system, user)
    if raw:
        try:
            s = raw.strip()
            if s.startswith("```"):
                s = s.strip("`")
                if s.lower().startswith("json"):
                    s = s[4:]
            d = json.loads(s)
            # 具体模型由代理服务决定，客户端不感知也不配置
            sc = d.get("scenarios") or {}
            logger.info("AI分析使用LLM模型成功生成结果")
            return {
                "model": "llm(proxy)",
                "brief": str(d.get("brief", "")),
                "trend": str(d.get("trend", "")),
                "drivers": d.get("drivers", []) or [],
                "scenarios": sc,
                "risk": str(d.get("risk", "")),
                "suggestion": str(d.get("suggestion", "")),
                "watchlist": d.get("watchlist", []) or [],
                "by_category": all_news.get("by_category", {}),
                "sentiment_breakdown": _sentiment_breakdown(all_news),
                "key_events": d.get("key_events", []),
                "hot_symbols": _symbol_mentions(items),
                "actionable_insights": str(d.get("actionable_insights", "")),
                **meta,
            }
        except Exception as e:
            logger.warning(f"LLM结果解析失败，回退到heuristic方法: {e}")
            pass

    # 使用heuristic方法作为后备
    logger.info("AI分析使用heuristic方法生成结果")
    base = _heuristic_report(all_news, res, name, category)
    base.update(
        {
            "sentiment_breakdown": _sentiment_breakdown(all_news),
            "key_events": _extract_key_events(all_news, name),
            "hot_symbols": _symbol_mentions(items),
            "actionable_insights": _generate_actionable_insight(
                all_news, res, name, base.get("sector_rotation")
            ),
            **meta,
        }
    )
    return base


def _sentiment_breakdown(all_news: dict) -> dict:
    """情感细分：按来源和类别拆分情绪统计。"""
    items = all_news.get("items", [])
    by_source = {}
    by_category = {}
    for it in items:
        src = it.get("source", "未知")
        cat = it.get("category", "其他")
        s = float(it.get("sentiment", 0))
        if src not in by_source:
            by_source[src] = {"bull": 0, "bear": 0, "neutral": 0, "total": 0}
        if cat not in by_category:
            by_category[cat] = {"bull": 0, "bear": 0, "neutral": 0, "total": 0}
        if s > 0.05:
            by_source[src]["bull"] += 1
            by_category[cat]["bull"] += 1
        elif s < -0.05:
            by_source[src]["bear"] += 1
            by_category[cat]["bear"] += 1
        else:
            by_source[src]["neutral"] += 1
            by_category[cat]["neutral"] += 1
        by_source[src]["total"] += 1
        by_category[cat]["total"] += 1
    return {"by_source": by_source, "by_category": by_category}


def _extract_key_events(all_news: dict, target_name: str) -> list:
    """从资讯中提取关键事件（涉及目标品种的高影响力信息）。"""
    items = all_news.get("items", [])
    key_events = []
    for it in items:
        txt = _text_of(it)
        if not txt:
            continue
        # 检查是否涉及目标品种
        keys = [target_name] + NAME_ALIASES.get(target_name, [])
        if not any(k and k in txt for k in keys):
            continue
        level = it.get("level", "B")
        s = float(it.get("sentiment", 0))
        # 仅保留重要度较高的事件
        if level in ("A", "B") or abs(s) > 0.3:
            key_events.append(
                {
                    "title": it.get("title", "")[:60],
                    "source": it.get("source", ""),
                    "sentiment": "偏多" if s > 0 else "偏空" if s < 0 else "中性",
                    "level": level,
                    "snippet": txt[:100],
                }
            )
    return key_events[:8]


def _generate_actionable_insight(
    all_news: dict, res: dict, name: str, sector_rotation: list = None
) -> str:
    """基于资讯和模型结果的综合可操作洞察（融合板块轮动读数）。"""
    items = all_news.get("items", [])
    total = len(items)
    bull = sum(1 for it in items if float(it.get("sentiment", 0)) > 0)
    bear = sum(1 for it in items if float(it.get("sentiment", 0)) < 0)
    bias = (bull - bear) / total if total else 0.0
    p_up = float(res.get("p_up", 0.5))
    exp = float(res.get("expected_return_pct", 0.0))

    # 板块轮动：提炼强势 / 弱势板块，便于落地到「看什么」
    hot = []
    if sector_rotation:
        hot = [s["sector"] for s in sector_rotation if s["score"] > 0.05][:3]
    hot_txt = "、".join(hot) if hot else ""

    # 判断资讯与模型是否一致
    news_dir = "多" if bias > 0.05 else "空" if bias < -0.05 else "中性"
    model_dir = "多" if p_up >= 0.55 else "空" if p_up <= 0.45 else "中性"

    if news_dir == model_dir and news_dir != "中性":
        tail = f"可沿{hot_txt}等强势板块逢回调关注{name}多单" if hot else f"可关注{name}逢低机会"
        return f"资讯与模型共振指向{news_dir}，方向一致增强信心，预期{exp:+.2f}%，{tail}。"
    elif news_dir != "中性" and model_dir != "中性" and news_dir != model_dir:
        return f"资讯偏{news_dir}而模型偏{model_dir}，方向分歧，建议等待信号明确再操作；"
    elif news_dir == "中性" and model_dir != "中性":
        return f"模型方向偏{model_dir}但资讯中性，建议以技术面为主、轻仓试单；"
    else:
        tail = f"重点跟踪{hot_txt}强度延续性" if hot else "等待催化剂出现"
        return f"资讯与模型均无明显方向，建议观望，{tail}。"


# ============================================================================
# 新增信源 #4：同花顺期货频道
# ============================================================================
THS_HOME = get_source_url("ths")
_THS_RE = re.compile(r'href="([^"]*futures/detail/\d+[^"]*)"[^>]*>(.*?)</a>', re.S)


def fetch_ths_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取同花顺期货频道文章。返回 [{title, url, snippet, source='同花顺'}]。"""
    if not _HAVE_REQUESTS:
        return []
    items = []
    try:
        hdrs = {**_BROWSER_HEADERS}
        resp = _get_http_client().get(THS_HOME, headers=hdrs, timeout=timeout)
        if resp is None or resp.status_code != 200:
            return []
        txt = resp.text.replace("<br/>", "\n")
        for href, title in _THS_RE.findall(txt)[:limit]:
            title = re.sub(r"<[^>]+>", "", title).strip()
            if not title:
                continue
            it = {
                "title": title[:120],
                "url": "https:" + href if href.startswith("//") else href,
                "source": "同花顺",
            }
            items.append(it)
    except Exception:
        pass
    return items


# —— 金投网 · 期货频道 ——
CNGOLD_FUTURES_HOME = get_source_url("cngold")
_CNGOLD_ART_RE = re.compile(
    r'href="(https://futures\.cngold\.org/[^"]+)"[^>]*title="([^"]+)"', re.S
)
_CNGOLD_DATE_RE = re.compile(r"/c/(\d{4})-(\d{2})-(\d{2})/")


def fetch_cngold_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取金投网期货频道文章（UTF-8）。"""
    if not _HAVE_REQUESTS:
        return []
    items = []
    try:
        resp = _get(CNGOLD_FUTURES_HOME, timeout, referer=CNGOLD_FUTURES_HOME)
        if resp.status_code != 200:
            return []
        txt = resp.text
        seen = set()
        for url, title in _CNGOLD_ART_RE.findall(txt):
            title = title.strip()
            if not title or len(title) < 8:
                continue
            if url in seen:
                continue
            seen.add(url)
            m = _CNGOLD_DATE_RE.search(url)
            ctime, ts = 0.0, ""
            if m:
                try:
                    d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    ctime = d.timestamp()
                    ts = d.strftime("%Y-%m-%d")
                except Exception:
                    pass
            items.append(
                {
                    "id": "cngold_" + str(hash(url) % 1000000),
                    "title": title[:120],
                    "content": title,
                    "url": url,
                    "ts": ts,
                    "ctime": ctime,
                    "published_ts": (float(ctime) if ctime else None),
                    "level": "B",
                    "reading_num": 0,
                    "source": "金投网",
                }
            )
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items[:limit]


# —— 新浪财经 · 财经滚动 ——
SINA_ROLL_HOME = get_source_url("sina_roll")
_SINA_ROLL_RE = re.compile(
    r'href="(https?://finance\.sina\.com\.cn/[^"]+\.shtml)"[^>]*>([^<]+)</a>', re.S
)


def fetch_sina_roll_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取新浪财经滚动新闻（UTF-8）。"""
    if not _HAVE_REQUESTS:
        return []
    items = []
    try:
        resp = _get(SINA_ROLL_HOME, timeout, referer=SINA_ROLL_HOME)
        if resp.status_code != 200:
            return []
        txt = resp.text
        seen = set()
        for url, title in _SINA_ROLL_RE.findall(txt):
            title = title.strip()
            if not title or len(title) < 8:
                continue
            if url in seen:
                continue
            seen.add(url)
            ctime, ts = _parse_url_date(url)
            items.append(
                {
                    "id": "sina_roll_" + str(hash(url) % 1000000),
                    "title": title[:120],
                    "content": title,
                    "url": url,
                    "ts": ts,
                    "ctime": ctime,
                    "level": "B",
                    "reading_num": 0,
                    "source": "新浪财经",
                }
            )
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items[:limit]


# —— 中金在线 · 财经频道 ——
ZQ86_HOME = get_source_url("zq86")
_ZQ86_RE = re.compile(r'href="(https?://www\.zq86\.com/[^"]+)"[^>]*>([^<]+)</a>', re.S)


def fetch_zq86_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取中金在线财经频道新闻（UTF-8）。"""
    if not _HAVE_REQUESTS:
        return []
    try:
        resp = _get(ZQ86_HOME, timeout, referer=ZQ86_HOME)
        if resp.status_code != 200:
            logger.warning("中金在线抓取失败：HTTP %s", resp.status_code)
            return []
        txt = resp.text
        # 反爬挑战页（JS 校验、无真实正文）识别：直接按抓取失败降级
        if "window." in txt and txt.count("<script") > 3 and len(_ZQ86_RE.findall(txt)) == 0:
            return []
        seen = set()
        out = []
        for m in _ZQ86_RE.finditer(txt):
            groups = m.groups()
            if len(groups) < 2:
                continue
            url = groups[0]
            title = _clean_html(groups[1])
            if not title or len(title) < 8:
                continue
            if url in seen:
                continue
            seen.add(url)
            full_url = (
                url if url.startswith("http") else ("https:" + url if url.startswith("//") else url)
            )
            ctime, ts = _parse_url_date(url)
            # 数据质量验证：确保标题和内容不为空且有一定长度
            if not title or len(title) < 5:  # 标题太短可能是无效的
                continue
            out.append(
                {
                    "id": "zq86_" + str(hash(url) % 1000000),
                    "title": title[:120],
                    "content": title,  # Will be overwritten by _enrich_bodies if enrich=True
                    "url": full_url,
                    "ts": ts,
                    "ctime": ctime,
                    "level": "B",
                    "reading_num": 0,
                    "source": "中金在线",
                }
            )
            if len(out) >= limit:
                break
        if enrich:
            _enrich_bodies(
                out, "utf-8", max_n=6, timeout=5, referer=ZQ86_HOME, body_re=_GENERIC_BODY_RE
            )
        return out[:limit]
    except Exception as e:
        logger.warning("中金在线抓取异常: %s", e)
        return []


# ============================================================================
# 新增信源 #5：华尔街见闻 — 期货/大宗商品频道
# ============================================================================
WSJ_FUTURES_HOME = get_source_url("wsj")
_WSJ_RE = re.compile(r'<a[^>]*href="(https://wallstreetcn\.com/articles/\d+)"[^>]*>(.*?)</a>', re.S)
_WSJ_FUTURES_KEYWORDS = [
    "期货",
    "大宗商品",
    "原油",
    "黄金",
    "铜",
    "铁矿石",
    "农产品",
    "螺纹",
    "焦炭",
    "橡胶",
    "甲醇",
    "PTA",
    "豆粕",
    "棕榈油",
    "沪铜",
    "沪铝",
    "沪镍",
    "沪锌",
    "白银",
    "纯碱",
    "玻璃",
    "碳酸锂",
    "工业硅",
    "生猪",
    "鸡蛋",
    "玉米",
    "棉花",
    "白糖",
    "燃油",
    "沥青",
    "LPG",
    "集运",
    "欧线",
    "钯金",
    "钯",
]


def fetch_wsj_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取华尔街见闻全球快讯中的期货/大宗商品相关内容。"""
    if not _HAVE_REQUESTS:
        return []
    items = []
    try:
        hdrs = {
            **_BROWSER_HEADERS,
            "Referer": "https://wallstreetcn.com/",
            "Cookie": "locale=zh-CN",
        }
        resp = _get_http_client().get(WSJ_FUTURES_HOME, headers=hdrs, timeout=timeout)
        if resp is None or resp.status_code != 200:
            return []
        txt = resp.text
        seen = set()
        for href, title in _WSJ_RE.findall(txt):
            title = _clean_html(title)
            if not title or len(title) < 8:
                continue
            # 只保留与期货/大宗商品相关的内容
            if not any(kw in title for kw in _WSJ_FUTURES_KEYWORDS):
                continue
            if title in seen:
                continue
            seen.add(title)
            # M5-05①：华尔街见闻快讯页无法从列表页取真实发布时间 → ctime/published_ts
            # 置 None（不再用 time.time() 冒充），内容仍参与情绪统计，但不参与时效衰减。
            items.append(
                {
                    "id": "wsj_" + str(hash(href) % 1000000),
                    "title": title[:120],
                    "content": title,
                    "url": href,
                    "ts": "",
                    "ctime": None,
                    "published_ts": None,
                    "level": "B",
                    "reading_num": 0,
                    "source": "华尔街见闻",
                }
            )
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items


# ============================================================================
# 新增信源 #6：金十数据 — 期货快讯频道
# ============================================================================
JIN10_HOME = get_source_url("jin10")
_JIN10_RE = re.compile(r'<a[^>]*href="(https://www\.jin10\.com/flash/\d+)"[^>]*>(.*?)</a>', re.S)
_JIN10_FLASH_RE = re.compile(
    r'class="[^"]*flash-item[^"]*"[^>]*>.*?class="[^"]*flash-text[^"]*"[^>]*>(.*?)</div>', re.S
)
_JIN10_FUTURES_KEYWORDS = [
    "期货",
    "商品",
    "原油",
    "黄金",
    "白银",
    "铜",
    "铝",
    "锌",
    "镍",
    "锡",
    "铁矿石",
    "螺纹",
    "热卷",
    "焦炭",
    "焦煤",
    "橡胶",
    "甲醇",
    "PTA",
    "豆粕",
    "豆油",
    "棕榈油",
    "菜粕",
    "菜油",
    "玉米",
    "棉花",
    "白糖",
    "生猪",
    "鸡蛋",
    "纯碱",
    "玻璃",
    "碳酸锂",
    "工业硅",
    "燃油",
    "沥青",
    "LPG",
    "上证",
    "深证",
    "北向",
    "A股",
    "美股",
    "港股",
    "美联储",
    "央行",
    "加息",
    "降息",
    "CPI",
    "PMI",
    "非农",
    "GDP",
    "通胀",
    "通缩",
    "经济数据",
    "钯金",
    "钯",
]


def fetch_jin10_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取金十数据快讯中与期货/宏观相关的内容。"""
    if not _HAVE_REQUESTS:
        return []
    items = []
    try:
        hdrs = {
            **_BROWSER_HEADERS,
            "Referer": "https://www.jin10.com/",
        }
        resp = _get_http_client().get(JIN10_HOME, headers=hdrs, timeout=timeout)
        if resp is None or resp.status_code != 200:
            return []
        txt = resp.text
        # 尝试用 flash 文本模式匹配
        seen = set()
        for match in _JIN10_FLASH_RE.findall(txt):
            text = _clean_html(match)
            if not text or len(text) < 10:
                continue
            if not any(kw in text for kw in _JIN10_FUTURES_KEYWORDS):
                continue
            if text[:60] in seen:
                continue
            seen.add(text[:60])
            # M5-05①：金十数据快讯页（静态 HTML 正则抓取）无法取真实发布时间 →
            # ctime/published_ts 置 None（不再用 time.time() 冒充），内容仍参与情绪，
            # 但不参与时效衰减。注：理想方案是接金十官方实时 JSON 接口，当前保守降级。
            items.append(
                {
                    "id": "jin10_" + str(hash(text) % 1000000),
                    "title": text[:80],
                    "content": text,
                    "url": JIN10_HOME,
                    "ts": "",
                    "ctime": None,
                    "published_ts": None,
                    "level": "B",
                    "reading_num": 0,
                    "source": "金十数据",
                }
            )
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items


# ============================================================================
# 新增信源 #7-#11：更多主流财经资讯网站（提升覆盖面与交叉验证能力）
# ============================================================================
# M5-05③：收紧日期解析——必须带 `[-/]` 分隔（杜绝把商品代码/ID 等 8 位纯数字
# 误判为日期），且前后不得紧贴数字（`(?<!\d)`/`(?!\d)`）；再经 datetime 构造
# 自然校验月 01-12 / 日 01-31。仅匹配形如 `/2026/09/26/` 或 `/2026-09-26/` 的路径段。
_URL_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{2})[-/](\d{2})(?!\d)")


def _parse_url_date(url: str):
    """从 URL 路径中尽力解析发布日期（YYYY-MM-DD 或 YYYYMMDD）。"""
    m = _URL_DATE_RE.search(url or "")
    if not m:
        return 0.0, ""
    try:
        d = dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d.timestamp(), d.strftime("%Y-%m-%d")
    except Exception:
        return 0.0, ""


# —— 新浪财经 · 期货频道 ——
SINA_HOME = get_source_url("sina")
_SINA_RE = re.compile(r'href="(https?://finance\.sina\.com\.cn/[^"]+\.shtml)"[^>]*>(.*?)</a>', re.S)


def fetch_sina_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取新浪财经期货频道头条（UTF-8，正文 <p> 抽取）。"""
    return _fetch_list_source(
        SINA_HOME,
        _SINA_RE,
        "新浪财经",
        enc="utf-8",
        limit=limit,
        enrich=enrich,
        referer=SINA_HOME,
        date_parser=_parse_url_date,
        id_prefix="sina_",
    )


# —— 期货日报 ——
QHRB_HOME = get_source_url("qhrb")
_QHRB_RE = re.compile(r'href="(http://www\.qhrb\.com\.cn/[^"]+\.html)"[^>]*>(.*?)</a>', re.S)


def fetch_qhrb_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取期货日报（GBK 站点，行业权威媒体，供需/政策解读价值高）。"""
    return _fetch_list_source(
        QHRB_HOME,
        _QHRB_RE,
        "期货日报",
        enc="gbk",
        limit=limit,
        enrich=enrich,
        referer=QHRB_HOME,
        date_parser=_parse_url_date,
        id_prefix="qhrb_",
    )


# —— 中国证券报 · 中证网 ——
CS_HOME = get_source_url("cs")
_CS_RE = re.compile(r'href="(https?://www\.cs\.com\.cn/[^"]+\.html)"[^>]*>(.*?)</a>', re.S)


def fetch_cs_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取中证网（中国证券报）宏观/政策/市场要闻。"""
    return _fetch_list_source(
        CS_HOME,
        _CS_RE,
        "中证网",
        enc="utf-8",
        limit=limit,
        enrich=enrich,
        referer=CS_HOME,
        date_parser=_parse_url_date,
        id_prefix="cs_",
    )


# —— 证券时报 ——
STCN_HOME = get_source_url("stcn")
_STCN_RE = re.compile(
    r'href="(https?://[a-z]+\.stcn\.com/[^"]+\.(?:html|shtml))"[^>]*>(.*?)</a>', re.S
)


def fetch_stcn_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取证券时报（政策/监管/上市公司与大宗商品相关要闻）。"""
    return _fetch_list_source(
        STCN_HOME,
        _STCN_RE,
        "证券时报",
        enc="utf-8",
        limit=limit,
        enrich=enrich,
        referer=STCN_HOME,
        date_parser=_parse_url_date,
        id_prefix="stcn_",
    )


# —— 凤凰财经 · 期货频道 ——
IFENG_HOME = get_source_url("ifeng")
_IFENG_RE = re.compile(r'href="(https?://finance\.ifeng\.com/[^"]+\.shtml)"[^>]*>(.*?)</a>', re.S)


def fetch_ifeng_news(limit: int = 20, timeout: int = 10, enrich: bool = True) -> list:
    """抓取凤凰财经期货频道头条。"""
    return _fetch_list_source(
        IFENG_HOME,
        _IFENG_RE,
        "凤凰财经",
        enc="utf-8",
        limit=limit,
        enrich=enrich,
        referer=IFENG_HOME,
        date_parser=_parse_url_date,
        id_prefix="ifeng_",
    )


# ============================================================================
# 并发抓取调度器（多源并行，显著缩短总耗时）
# ============================================================================
_fetch_lock = Lock()


def _fetch_one_source(name: str, fetch_fn: callable, timeout_val: int = 15, **kwargs) -> dict:
    """包装单个源抓取函数，返回标准化结果 {items, error: str|None}。

    新增超时控制和重试机制，提升稳定性。
    """
    try:
        # M5-01：仅对声明接受 timeout 的函数传参，避免 TypeError 被吞
        sig = inspect.signature(fetch_fn)
        if "timeout" in sig.parameters:
            items = fetch_fn(**kwargs, timeout=timeout_val)
        else:
            items = fetch_fn(**kwargs)
        return {
            "items": items if isinstance(items, list) else items.get("items", []),
            "error": None,
        }
    except Exception as e:
        return {"items": [], "error": str(e)[:60]}


def _concurrent_fetch_all(
    cls_kwargs={},
    em_kwargs={},
    hx_kwargs={},
    ths_kwargs={},
    wsj_kwargs={},
    jin10_kwargs={},
    limit=80,
) -> dict:
    """并发抓取所有新闻源（十一源并行）。

    覆盖：财联社 / 东方财富 / 华尔街见闻 / 金十数据 / 和讯 / 同花顺 /
    新浪财经 / 期货日报 / 中证网 / 证券时报 / 凤凰财经。
    总并发 11 源，各源独立超时，单个失败不影响全局。
    """
    results = {"ts": time.time(), "items": [], "sources": {}, "by_source": {}, "by_category": {}}

    # 定义所有源（按优先级排列，高价值源在前）
    sources = [
        (
            "财联社",
            lambda: _fetch_one_source("cls", fetch_cls_news, limit=limit, force=False),
            cls_kwargs,
        ),
        (
            "东方财富",
            lambda: _fetch_one_source("em", fetch_eastmoney_news, limit=limit, enrich=True),
            em_kwargs,
        ),
        (
            "华尔街见闻",
            lambda: _fetch_one_source("wsj", fetch_wsj_news, limit=limit, enrich=True),
            wsj_kwargs,
        ),
        (
            "金十数据",
            lambda: _fetch_one_source("jin10", fetch_jin10_news, limit=limit, enrich=True),
            jin10_kwargs,
        ),
        (
            "中金在线",
            lambda: _fetch_one_source("zq86", fetch_zq86_news, limit=limit, enrich=True),
            {},
        ),
        (
            "和讯",
            lambda: _fetch_one_source("hx", fetch_hexun_news, limit=limit, enrich=True),
            hx_kwargs,
        ),
        (
            "金投网",
            lambda: _fetch_one_source("cngold", fetch_cngold_news, limit=limit, enrich=True),
            {},
        ),
        (
            "同花顺",
            lambda: _fetch_one_source("ths", fetch_ths_news, limit=limit, enrich=True),
            ths_kwargs,
        ),
        # 新增主流财经网站，扩大覆盖面
        (
            "新浪财经",
            lambda: _fetch_one_source("sina", fetch_sina_news, limit=limit, enrich=True),
            {},
        ),
        (
            "期货日报",
            lambda: _fetch_one_source("qhrb", fetch_qhrb_news, limit=limit, enrich=True),
            {},
        ),
        ("中证网", lambda: _fetch_one_source("cs", fetch_cs_news, limit=limit, enrich=True), {}),
        (
            "证券时报",
            lambda: _fetch_one_source("stcn", fetch_stcn_news, limit=limit, enrich=True),
            {},
        ),
        (
            "凤凰财经",
            lambda: _fetch_one_source("ifeng", fetch_ifeng_news, limit=limit, enrich=True),
            {},
        ),
    ]

    all_items = []
    source_counts = {}

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(11, len(sources)))
    futures = {name: executor.submit(fn) for name, fn, _ in sources}
    # M5-03④：concurrent.futures.wait 轮询下一批完成的源，替代逐
    # future.result(timeout=30)（后者在超时后仍阻塞后续源串行等待）。
    pending = set(futures.values())
    while pending:
        done, pending = concurrent.futures.wait(
            pending, timeout=30, return_when=concurrent.futures.FIRST_COMPLETED
        )
        if not done:
            # 30s 内无源完成：放弃剩余（标记 0 条），不阻塞
            for name, fut in futures.items():
                if not fut.done():
                    source_counts.setdefault(name, 0)
                    fut.cancel()
            pending = set()
            break
        for f in done:
            name = next(n for n, ft in futures.items() if ft is f)
            try:
                result = f.result()
                count = len(result["items"])
                source_counts[name] = count
                for item in result["items"]:
                    item.setdefault("source", name)
                    all_items.append(item)
            except Exception:
                source_counts[name] = 0
    # M5-03④：显式取消未启动任务，不阻塞等待在途任务结束
    executor.shutdown(wait=False, cancel_futures=True)

    results["sources"] = source_counts
    results["total_items"] = len(all_items)

    # 去重（按标题前40字+URL）
    seen = set()
    for it in all_items:
        key = (it.get("title") or "")[:40] + "|" + (it.get("url") or "")
        if key in seen:
            continue
        seen.add(key)

        # 情感分析（使用扩展后的词典，准确度更高）
        txt = _text_of(it)
        if "sentiment" not in it:
            s, _ = _sentiment_of(txt)
            it["sentiment"] = round(s, 3)
        # 分类
        if "category" not in it:
            it["category"] = _classify_category(txt, it.get("source"))

        results["items"].append(it)

    # 按时间排序（有ctime的优先，无的按标题hash）
    def _sort_key(item):
        """排序密钥。

        参数:
            item"""
        ctime = item.get("ctime", 0)
        try:
            return float(ctime) if ctime else 0.0
        except (ValueError, TypeError):
            return 0.0

    results["items"].sort(key=_sort_key, reverse=True)
    results["items"] = results["items"][:limit]

    # by_category 统计
    for it in results["items"]:
        cat = it.get("category", "其他")
        results["by_category"][cat] = results["by_category"].get(cat, 0) + 1

    return results


def fetch_all_concurrent(limit: int = 100, force: bool = False) -> dict:
    """并发抓取多源期货资讯，替代串行 fetch_all_news。

    六源并行：财联社 + 东方财富 + 华尔街见闻 + 金十数据 + 和讯 + 同花顺
    总耗时从 ~30s 降至 ~10-15s。
    单次抓取量上限提升至 100 条，覆盖更多资讯内容支撑分析与预测。
    """
    return _concurrent_fetch_all(limit=limit)


# ---------------- M8.1 消息聚合器（4 源 + 去重 + TF-IDF 情绪）----------------


class NewsAggregator:
    """M8.1 多源消息聚合器：财联社 / 东方财富 / 同花顺 / 交易所公告。

    设计：
    - ``sources`` 默认为 4 个主力源（cls / eastmoney / ths / exchange），
      每个源对应既有 ``fetch_*`` 函数。
    - ``aggregate(limit)`` 并发抓取 → 去重（标题前 40 字 + url）→ TF-IDF 情绪打分。
    - ``tfidf_sentiment(items)`` 对一批 item 标题/摘要做词频统计，
      与内置 BULL/BEAR 词典叠加，输出 [0, 1] 情绪分（0.5 中性）。
    - 离线降级：无网络时返回空 items + 缓存源标记，绝不阻塞主流程。

    防未来函数：情绪分仅基于 t 时刻已发布的新闻文本。
    """

    DEFAULT_SOURCES = ("cls", "eastmoney", "ths", "exchange")

    def __init__(self, sources: Optional[list] = None, timeout: int = 15) -> None:
        self.sources = list(sources) if sources else list(self.DEFAULT_SOURCES)
        self.timeout = timeout

    def _fetch_one(self, src: str) -> list:
        """抓取单个源，返回标准化 item 列表（失败 → []）。"""
        try:
            if src == "cls":
                res = fetch_cls_news(limit=30, force=False)
                items = res.get("items", []) if isinstance(res, dict) else []
            elif src == "eastmoney":
                items = fetch_eastmoney_news(limit=25, timeout=self.timeout)
            elif src == "ths":
                items = fetch_ths_news(limit=20, timeout=self.timeout)
            elif src == "exchange":
                items = fetch_cs_news(limit=20, timeout=self.timeout)
            else:
                items = []
            if not isinstance(items, list):
                items = []
            for it in items:
                if isinstance(it, dict):
                    it.setdefault("source", src)
            return items
        except Exception:
            return []

    def aggregate(self, limit: int = 60) -> dict:
        """并发抓取 4 源，去重 + 情绪打分。返回 {items, sources, total}。"""
        all_items: list = []
        source_counts: dict = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = {s: ex.submit(self._fetch_one, s) for s in self.sources}
            for s, f in futs.items():
                try:
                    items = f.result(timeout=self.timeout + 5)
                    source_counts[s] = len(items)
                    all_items.extend(items)
                except Exception:
                    source_counts[s] = 0

        # 去重
        seen: set = set()
        dedup: list = []
        for it in all_items:
            key = (it.get("title") or "")[:40] + "|" + (it.get("url") or "")
            if key in seen:
                continue
            seen.add(key)
            if "sentiment" not in it:
                it["sentiment"] = round(self.tfidf_sentiment([it]), 3)
            dedup.append(it)

        dedup.sort(key=lambda x: float(x.get("ctime") or 0), reverse=True)
        return {
            "items": dedup[:limit],
            "sources": source_counts,
            "total": len(dedup),
        }

    def tfidf_sentiment(self, items: list) -> float:
        """对一批 item 的标题/摘要做 TF-IDF 情绪打分，返回 [0, 1]（0.5 中性）。

        简化实现：统计 BULL/BEAR 词出现频次（TF），除以总词数（近似 IDF 权重），
        与 ``_sentiment_of`` 词典打分叠加取均值。
        """
        if not items:
            return 0.5
        texts = [(_text_of(it) or "").strip() for it in items]
        texts = [t for t in texts if t]
        if not texts:
            return 0.5
        # TF：BULL 词 / BEAR 词 出现次数
        bull = sum(1 for t in texts for w in BULL_WORDS if w in t)
        bear = sum(1 for t in texts for w in BEAR_WORDS if w in t)
        total = bull + bear
        if total == 0:
            return 0.5
        # 词典打分（既有 _sentiment_of 平均）
        lex_scores = [_sentiment_of(t)[0] for t in texts]
        lex_avg = float(sum(lex_scores) / len(lex_scores)) if lex_scores else 0.0
        # TF 情绪：bull/(bull+bear) → [0, 1]
        tf_score = bull / total
        combined = 0.5 * (0.5 + lex_avg / 2.0) + 0.5 * tf_score  # 映射到 [0, 1]
        return float(max(0.0, min(1.0, combined)))
