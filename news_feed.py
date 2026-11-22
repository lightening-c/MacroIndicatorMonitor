"""Cached macro and markets headlines from the Eastmoney and CLS public feeds."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from feed_cache import load_feed_cache, save_feed_cache

_TTL = 300
_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_REFRESHING = False
_CACHE_FILE = "news_feed_cache.json"
_DEFAULT_CACHE = {"ts": 0.0, "updated_at": None, "items": [], "sources": [], "error": None}
_CACHE = load_feed_cache(_CACHE_FILE, _DEFAULT_CACHE)
_KEYWORDS = (
    "宏观", "GDP", "PMI", "社融", "信贷", "CPI", "PPI", "通胀", "通缩",
    "降准", "降息", "央行", "货币政策", "财政", "专项债", "国债", "收益率",
    "汇率", "人民币", "出口", "进口", "外贸", "关税", "房地产", "楼市",
    "地产", "基建", "就业", "美联储", "美债", "LPR", "债券", "利率",
    "资本市场", "金融", "经济", "消费", "投资", "制造业", "服务业",
    "A股", "股市", "港股", "大宗商品", "监管", "上市公司", "交易所",
)


def _text(value):
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "nat", "none"} else text


def _is_relevant(title, summary):
    text = title + " " + summary
    return any(word.lower() in text.lower() for word in _KEYWORDS)


def _timestamp(value):
    text = _text(value)
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text.replace("T", " ")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text[:19]


def fetch_eastmoney():
    params = {"client": "web", "biz": "web_724", "fastColumn": "102",
              "sortEnd": "", "pageSize": "200", "req_trace": "1710315450384"}
    url = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList?" + urlencode(params)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://kuaixun.eastmoney.com/"})
    with urlopen(request, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    rows = []
    for row in (payload.get("data") or {}).get("fastNewsList") or []:
        title, summary = _text(row.get("title")), _text(row.get("summary"))
        if not title or not _is_relevant(title, summary):
            continue
        code = _text(row.get("code"))
        rows.append({"title": title, "summary": summary[:220],
                     "time": _timestamp(row.get("showTime")),
                     "link": f"https://finance.eastmoney.com/a/{code}.html" if code else "https://kuaixun.eastmoney.com/",
                     "source": "东方财富"})
    return rows


def fetch_cls():
    url = "https://www.cls.cn/v1/roll/get_roll_list"
    params = {"app": "CailianpressWeb", "category": "", "last_time": int(time.time()),
              "os": "web", "refresh_type": "1", "rn": "20", "sv": "8.4.6"}
    raw = urlencode(params)
    params["sign"] = hashlib.md5(hashlib.sha1(raw.encode("utf-8")).hexdigest().encode("utf-8")).hexdigest()
    request = Request(url + "?" + urlencode(params), headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://www.cls.cn/telegraph"})
    with urlopen(request, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    rows = []
    for row in (payload.get("data") or {}).get("roll_data") or []:
        title, summary = _text(row.get("title")), _text(row.get("content"))
        if not title or not _is_relevant(title, summary):
            continue
        try:
            published = datetime.fromtimestamp(int(row.get("ctime")), timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError):
            published = ""
        rows.append({"title": title, "summary": summary[:220],
                     "time": _timestamp(published), "link": "https://www.cls.cn/telegraph",
                     "source": "财联社"})
    return rows


def _news_snapshot(cached=True):
    with _LOCK:
        snapshot = dict(_CACHE)
    age = max(0.0, time.time() - snapshot["ts"]) if snapshot["ts"] else None
    snapshot.update(cached=cached, stale=bool(age is not None and age >= _TTL),
                    refreshing=_REFRESHING, age_seconds=int(age) if age is not None else None)
    return snapshot


def get_macro_news_snapshot(force=False):
    global _REFRESHING
    if not force:
        # Serve disk/memory immediately, even while the scheduled refresh is
        # waiting on a slow upstream. The browser never waits on feed vendors.
        return _news_snapshot(cached=True)

    with _FETCH_LOCK:
        _REFRESHING = True
        try:
            sources = [("东方财富", fetch_eastmoney), ("财联社", fetch_cls)]
            items, source_status = [], []
            with ThreadPoolExecutor(max_workers=len(sources)) as pool:
                jobs = [(name, pool.submit(fetch)) for name, fetch in sources]
                for name, job in jobs:
                    try:
                        records = job.result(timeout=22)
                        items.extend(records)
                        source_status.append({"name": name, "ok": True, "count": len(records)})
                    except Exception as exc:
                        source_status.append({"name": name, "ok": False,
                                              "error": f"{type(exc).__name__}: {str(exc)[:120]}"})

            seen, unique = set(), []
            for item in items:
                key = item["title"].strip().lower()
                if key in seen:
                    continue
                seen.add(key)
                unique.append(item)
            unique.sort(key=lambda item: item.get("time", ""), reverse=True)

            with _LOCK:
                if unique:
                    partial_error = None
                    if any(not source["ok"] for source in source_status):
                        unavailable = "、".join(source["name"] for source in source_status if not source["ok"])
                        partial_error = f"部分资讯源暂不可用：{unavailable}"
                    _CACHE.update(ts=time.time(), updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  items=unique[:30], sources=source_status, error=partial_error)
                elif not _CACHE["items"]:
                    _CACHE.update(sources=source_status, error="资讯源暂时没有返回相关内容")
                else:
                    _CACHE["sources"] = source_status
                    _CACHE["error"] = "本轮抓取失败，继续显示上次成功结果"
                saved = dict(_CACHE)
            save_feed_cache(_CACHE_FILE, saved)
            return _news_snapshot(cached=False)
        finally:
            _REFRESHING = False


def get_macro_news(limit=30, force=False):
    return get_macro_news_snapshot(force=force)["items"][:limit]
