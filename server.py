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
from research_review import get_research_review_snapshot

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
UPDATE = {"running": False, "last_update": None, "last_result": None, "current_step": None}
try:
    UPDATE.update(json.loads((DATA / "update_log.json").read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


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
        elif path == "news":
            self.write(await asyncio.to_thread(get_macro_news_snapshot))
        elif path == "research":
            snapshot = await asyncio.to_thread(get_macro_reports_snapshot)
            try:
                analysis = await asyncio.to_thread(
                    lambda: json.loads((DATA / "analysis_result.json").read_text(encoding="utf-8")))
            except (OSError, ValueError):
                analysis = {}
            snapshot["review"] = await asyncio.to_thread(
                get_research_review_snapshot, snapshot, analysis)
            self.write(snapshot)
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
    def get(self, path="dashboard.html", include_body=True):
        if not path:
            path = "dashboard.html"
        return super().get(path, include_body=include_body)

    def set_extra_headers(self, path):
        self.set_header("Cache-Control", "no-cache")


def make_app():
    return tornado.web.Application([
        (r"/api/(.*)", API),
        (r"/", Dashboard, {"path": str(BASE), "default_filename": "dashboard.html"}),
        (r"/(.*)", Dashboard, {"path": str(BASE)}),
    ], debug=False)


def _refresh_feed_loop(refresh, interval):
    while True:
        try:
            refresh(force=True)
        except Exception as exc:
            print(f"[WARN] feed refresh failed: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    app = make_app()
    app.listen(int(os.environ.get("PORT", "4321")), address="127.0.0.1", xheaders=True)
    threading.Thread(target=_refresh_feed_loop, args=(get_macro_news_snapshot, 300), daemon=True).start()
    threading.Thread(target=_refresh_feed_loop, args=(get_macro_reports_snapshot, 4 * 60 * 60), daemon=True).start()
    tornado.ioloop.IOLoop.current().start()
