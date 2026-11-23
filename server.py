"""Public macro indicator dashboard."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

import tornado.ioloop
import tornado.web
from news_feed import get_macro_news_snapshot
from research_feed import get_macro_reports_snapshot

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
UPDATE = {"running": False, "last_update": None, "last_result": None, "current_step": None}
try:
    UPDATE.update(json.loads((DATA / "update_log.json").read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


def sample_rows(rows, limit):
    if not isinstance(rows, list) or len(rows) <= limit:
        return rows if isinstance(rows, list) else []
    if limit <= 1:
        return rows[-1:]
    last = len(rows) - 1
    return [rows[round(index * last / (limit - 1))] for index in range(limit)]


def miniapp_snapshot():
    text = (DATA / "analysis_data.js").read_text(encoding="utf-8").strip()
    prefix = "window.__ANALYSIS_DATA__ ="
    start = text.find(prefix)
    if start < 0:
        raise ValueError("宏观快照格式不正确")
    data = json.loads(text[start + len(prefix):].strip().removesuffix(";"))
    for rows in (data.get("indicators") or {}).values():
        for item in rows:
            item["ts_data"] = sample_rows(item.get("ts_data", []), 45)
    for item in (data.get("decomposition") or {}).values():
        for key, points in item.items():
            item[key] = sample_rows(points, 24) if isinstance(points, list) else points
    for key, points in (data.get("composite_indices") or {}).items():
        data["composite_indices"][key] = sample_rows(points, 60)
    accounting = data.get("accounting") or {}
    for key in ("production", "demand", "income", "gap"):
        if isinstance(accounting.get(key), list):
            accounting[key] = sample_rows(accounting[key], 120)
    return data


def update_job():
    steps = [("采集数据", "fetch_data.py"), ("分析引擎", "analyze.py"), ("数据自检", "smoke_test.py")]
    results = []
    try:
        for i, (label, script) in enumerate(steps):
            UPDATE["current_step"] = f"{i+1}/{len(steps)} {label}"
            p = subprocess.run([sys.executable, str(BASE / script)], cwd=BASE, text=True, capture_output=True, timeout=300)
            results.append({"step": label, "ok": p.returncode == 0, "output": (p.stdout if p.returncode == 0 else p.stderr)[-500:]})
            if p.returncode:
                break
        UPDATE["last_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        UPDATE["last_result"] = {"success": bool(results) and all(x["ok"] for x in results), "steps": results}
    except Exception as exc:
        UPDATE["last_result"] = {"success": False, "error": str(exc)}
    finally:
        UPDATE["running"] = False
        UPDATE["current_step"] = None
        DATA.mkdir(exist_ok=True)
        (DATA / "update_log.json").write_text(json.dumps({k: UPDATE[k] for k in ("last_update", "last_result")}, ensure_ascii=False), encoding="utf-8")


class API(tornado.web.RequestHandler):
    async def get(self, path=""):
        if path == "status":
            self.write({"ok": True, **UPDATE})
        elif path == "miniapp/snapshot":
            try:
                data = await asyncio.to_thread(miniapp_snapshot)
                self.set_header("Cache-Control", "public, max-age=60")
                self.write(data)
            except Exception as exc:
                self.set_status(503)
                self.write({"ok": False, "error": "mini-program snapshot unavailable"})
                print(f"[MINIAPP] snapshot failed: {type(exc).__name__}: {exc}", flush=True)
        elif path == "news":
            self.write(await asyncio.to_thread(get_macro_news_snapshot))
        elif path == "research":
            self.write(await asyncio.to_thread(get_macro_reports_snapshot))
        else:
            self.set_status(404)
            self.write({"ok": False})

    def post(self, path=""):
        if self.request.path != "/api/update":
            self.set_status(404)
            return
        origin = self.request.headers.get("Origin")
        if origin and urlsplit(origin).netloc.lower() != self.request.host.lower():
            self.set_status(403)
            self.write({"ok": False, "message": "跨站请求被拒绝"})
            return
        if UPDATE["running"]:
            self.set_status(409)
            self.write({"ok": False, "message": "更新正在运行中"})
            return
        UPDATE["running"] = True
        threading.Thread(target=update_job, daemon=True).start()
        self.write({"ok": True, "message": "更新已启动"})


class Dashboard(tornado.web.StaticFileHandler):
    def head(self, path=""):
        return super().head(path or "dashboard.html")

    def get(self, path="dashboard.html", include_body=True):
        if not path:
            path = "dashboard.html"
        if path == "dashboard.html":
            try:
                data_stat = (DATA / "analysis_data.js").stat()
                version = f"{data_stat.st_mtime_ns}-{data_stat.st_size}"
            except OSError:
                version = "0"
            html = (BASE / "dashboard.html").read_text(encoding="utf-8")
            self.set_header("Content-Type", "text/html; charset=UTF-8")
            self.set_header("Cache-Control", "no-cache")
            self.finish(html.replace("__ANALYSIS_DATA_VERSION__", version))
            return
        return super().get(path, include_body=include_body)

    def compute_etag(self):
        if self.request.path in ("/", "/dashboard.html"):
            return tornado.web.RequestHandler.compute_etag(self)
        return super().compute_etag()

    def set_extra_headers(self, path):
        if path == "data/analysis_data.js":
            self.set_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.set_header("Cache-Control", "no-cache")


def make_app():
    return tornado.web.Application([
        (r"/api/(.*)", API),
        (r"/", Dashboard, {"path": str(BASE), "default_filename": "dashboard.html"}),
        (r"/(.*)", Dashboard, {"path": str(BASE)}),
    ], debug=False, compress_response=True)


def _refresh_feed_loop(refresh, interval):
    while True:
        due = time.monotonic() + interval
        try:
            refresh(force=True)
        except Exception as exc:
            print(f"[WARN] feed refresh failed: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(max(0, due - time.monotonic()))


if __name__ == "__main__":
    app = make_app()
    app.listen(int(os.environ.get("PORT", "4321")), address="127.0.0.1", xheaders=True)
    threading.Thread(target=_refresh_feed_loop, args=(get_macro_news_snapshot, 300), daemon=True).start()
    threading.Thread(target=_refresh_feed_loop, args=(get_macro_reports_snapshot, 4 * 60 * 60), daemon=True).start()
    tornado.ioloop.IOLoop.current().start()
