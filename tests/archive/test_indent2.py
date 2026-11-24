def _fetch_body(url, enc, timeout, referer, bre):
    return []


def _enrich():
    enc = "utf-8"
    timeout = 5
    referer = None
    bre = None
    cand = [{"url": "http://x"}]
    ex = None
    import concurrent.futures
    futs = {ex.submit(_fetch_body, it["url"], enc, timeout,
                      referer, bre): it for it in cand}
    return futs
