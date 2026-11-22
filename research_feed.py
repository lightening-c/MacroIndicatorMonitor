"""Latest public macro research metadata from Sina Finance's report index."""
from datetime import datetime
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import threading
import time
from urllib.request import Request, urlopen

_URL = "https://stock.finance.sina.com.cn/stock/go.php/vReport_List/kind/macro/index.phtml"
_TTL = 4 * 60 * 60
_LOCK = threading.Lock()
_CACHE = {"ts": 0.0, "updated_at": None, "items": [], "error": None}


class _VisibleTextParser(HTMLParser):
    """Collect visible report-page text while skipping scripts and styles."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        elif not self.skip and tag in ("br", "p", "div", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1
        elif not self.skip and tag in ("p", "div", "li"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data.strip())


def _fetch_abstract(item):
    """Read only the public core-view section; do not download report attachments."""
    link = item.get("link", "")
    if not link.startswith("https://stock.finance.sina.com.cn/stock/go.php/vReport_Show/"):
        return None
    request = Request(link, headers={"User-Agent": "Mozilla/5.0 (compatible; MacroIndicatorMonitor/1.0)"})
    with urlopen(request, timeout=7) as response:
        raw = response.read(700_000)
        encoding = response.headers.get_content_charset() or "gb18030"
    html = raw.decode(encoding, "replace")
    parser = _VisibleTextParser()
    parser.feed(html)
    text = re.sub(r"\s+", " ", " ".join(parser.parts))
    start = text.find("核心观点")
    if start < 0:
        start = text.find("摘要")
        if start < 0:
            return None
        start += 2
    else:
        start += len("核心观点")
    body = text[start:].lstrip(" ：:　")
    stop_positions = [body.find(marker) for marker in ("风险提示", "风险揭示", "免责声明", "重要声明")]
    stop_positions = [pos for pos in stop_positions if pos > 0]
    if stop_positions:
        body = body[:min(stop_positions)]
    body = re.sub(r"(?:数据推荐|最新投资评级|目标涨幅排名)[\s\S]*$", "", body).strip()
    return body[:2200] or None


def _enrich_abstracts(items):
    # The Sina index has metadata only. Fetch a bounded number of public detail
    # pages concurrently so this work stays off the request/analysis path.
    targets = items[:12]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_fetch_abstract, item): item for item in targets}
        for future in as_completed(futures):
            item = futures[future]
            try:
                item["abstract"] = future.result()
                item["abstract_status"] = "ok" if item["abstract"] else "unavailable"
            except Exception:
                item["abstract"] = None
                item["abstract_status"] = "unavailable"
    for item in items[len(targets):]:
        item["abstract"] = None
        item["abstract_status"] = "not_fetched"
    return items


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
    return _enrich_abstracts(items[:20])


def get_macro_reports_snapshot(force=False):
    now = time.time()
    with _LOCK:
        if not force and _CACHE["items"] and now - _CACHE["ts"] < _TTL:
            return {**_CACHE, "cached": True}
        try:
            items = _fetch()
            if not items:
                raise ValueError("研报列表没有解析出宏观报告")
            _CACHE.update(ts=time.time(), updated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          items=items, error=None)
        except Exception as exc:
            if not _CACHE["items"]:
                _CACHE["error"] = f"研报源暂不可用：{type(exc).__name__}"
            else:
                _CACHE["error"] = "本轮抓取失败，继续显示上次成功结果"
        return {**_CACHE, "cached": False}
