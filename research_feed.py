"""Latest public macro research metadata from Sina Finance's report index."""
from datetime import datetime
from html.parser import HTMLParser
import threading
import time
from urllib.request import Request, urlopen

from feed_cache import load_feed_cache, save_feed_cache

_URL = "https://stock.finance.sina.com.cn/stock/go.php/vReport_List/kind/macro/index.phtml"
_TTL = 4 * 60 * 60
_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_REFRESHING = False
_CACHE_FILE = "research_feed_cache.json"
_DEFAULT_CACHE = {"ts": 0.0, "updated_at": None, "items": [], "error": None}
_CACHE = load_feed_cache(_CACHE_FILE, _DEFAULT_CACHE)


class _ReportParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = []
        elif tag == "td" and self.row is not None:
            self.cell = {"text": [], "href": ""}
        elif tag == "a" and self.cell is not None:
            self.link = attrs.get("href", "")
            if self.link:
                self.cell["href"] = self.link

    def handle_data(self, data):
        if self.cell is not None:
            text = " ".join(data.split())
            if text:
                self.cell["text"].append(text)

    def handle_endtag(self, tag):
        if tag == "a":
            self.link = None
        elif tag == "td" and self.cell is not None and self.row is not None:
            self.row.append({"text": " ".join(self.cell["text"]), "href": self.cell["href"]})
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def _fetch():
    request = Request(_URL, headers={"User-Agent": "Mozilla/5.0 (compatible; MacroIndicatorMonitor/1.0)"})
    with urlopen(request, timeout=18) as response:
        html = response.read().decode("gb18030", "replace")

    parser = _ReportParser()
    parser.feed(html)
    items = []
    for row in parser.rows:
        if len(row) < 6:
            continue
        title, kind, date, organization, analyst = (row[i]["text"] for i in (1, 2, 3, 4, 5))
        href = row[1]["href"]
        if not title or kind != "宏观" or not date or not organization or not href:
            continue
        if href.startswith("//"):
            href = "https:" + href
        elif href.startswith("/"):
            href = "https://stock.finance.sina.com.cn" + href
        elif not href.startswith("https://"):
            continue
        items.append({"title": title, "date": date, "organization": organization,
                      "analyst": analyst, "link": href, "source": "新浪财经研报列表"})

    items.sort(key=lambda item: item["date"], reverse=True)
    return items[:20]


def _research_snapshot(cached=True):
    with _LOCK:
        snapshot = dict(_CACHE)
    age = max(0.0, time.time() - snapshot["ts"]) if snapshot["ts"] else None
    snapshot.update(cached=cached, stale=bool(age is not None and age >= _TTL),
                    refreshing=_REFRESHING, age_seconds=int(age) if age is not None else None)
    return snapshot


def get_macro_reports_snapshot(force=False):
    global _REFRESHING
    if not force:
        # Return the persisted snapshot immediately; refresh runs independently.
        return _research_snapshot(cached=True)

    with _FETCH_LOCK:
        _REFRESHING = True
        try:
            try:
                items = _fetch()
                if not items:
                    raise ValueError("研报列表没有解析出宏观报告")
                with _LOCK:
                    _CACHE.update(ts=time.time(), updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                  items=items, error=None)
            except Exception as exc:
                reason = type(exc).__name__
                status_code = getattr(exc, "code", None)
                if status_code is not None:
                    reason += f" HTTP {status_code}"
                elif isinstance(exc, ValueError) and str(exc) == "研报列表没有解析出宏观报告":
                    reason = "页面结构解析未匹配"
                with _LOCK:
                    if not _CACHE["items"]:
                        _CACHE["error"] = f"研报抓取失败：{reason}"
                    else:
                        _CACHE["error"] = f"本轮抓取失败（{reason}），继续显示上次成功结果"
            with _LOCK:
                saved = dict(_CACHE)
            save_feed_cache(_CACHE_FILE, saved)
            return _research_snapshot(cached=False)
        finally:
            _REFRESHING = False
