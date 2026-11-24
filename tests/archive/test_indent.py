_JIN10_FLASH_RE = re.compile(
                            "x")

_WSJ_FUTURES_KEYWORDS = ["期货",
                          "沪铜"]

_CAT_POLICY = ["政策",
                "收储"]

_CAT_ANALYSIS = ["分析",
                  "行情"]

_CAT_DYNAMICS = ["收盘",
                  "跳水"]

def news_bias_for_symbol(symbol: str, name: str, category: str = "",
                        news: dict | None = None) -> dict:
    return {}

def fetch_hexun_news(limit: int = 25, timeout: int = 10,
                      enrich: bool = True) -> list:
    return []

def _enrich_bodies(items: list, enc: str, max_n: int = 6, timeout: int = 5,
                     referer: str = None, body_re=None) -> None:
    pass

def fetch_all_news(limit: int = 60, force: bool = False,
                    use_cls: bool = True, use_em: bool = True,
                    use_hx: bool = True,
                    per_source_timeout: int = 25,
                    on_progress: "Optional[Callable[[int, int, str], None]]" = None,
                    should_abort: "Optional[Callable[[], bool]]" = None) -> dict:
    return {}

def _llm_chat(system: str, user: str, *, max_tokens: int = 1600,
               temperature: float = 0.35) -> str | None:
    return None

_NEGATORS = ["不", "未",
            "暂未"]

def _wrap():
    user = (f"a"
             f"b")
    futs = {ex.submit(_fetch_body, it["url"], enc, timeout,
                              referer, bre): it for it in cand}
