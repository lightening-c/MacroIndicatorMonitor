"""Macro indicator dashboard with authentication shared with AssetManagement."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from datetime import datetime

import tornado.ioloop
import tornado.web

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
USERS_FILE = Path(os.environ.get("USERS_FILE", "/root/assetmanagement/资管系统/data/users.json"))
UPDATE = {"running": False, "last_update": None, "last_result": None, "current_step": None}
if not os.environ.get("COOKIE_SECRET") or not USERS_FILE.is_file():
    raise RuntimeError("COOKIE_SECRET and shared USERS_FILE are required")
try:
    UPDATE.update(json.loads((DATA / "update_log.json").read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


def users():
    return json.loads(USERS_FILE.read_text(encoding="utf-8"))


def verify(password, encoded):
    if encoded.startswith("pbkdf2_sha256$"):
        _, rounds, salt, expected = encoded.split("$", 3)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.urlsafe_b64decode(salt), int(rounds))
        return hmac.compare_digest(actual, base64.urlsafe_b64decode(expected))
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), encoded)


class Base(tornado.web.RequestHandler):
    def prepare(self):
        if self.request.path in ("/login", "/static/login.css"):
            return
        if not self.get_secure_cookie("auth_user"):
            if self.request.path.startswith("/api/"):
                self.set_status(401)
                self.write({"ok": False, "message": "请先登录"})
                raise tornado.web.Finish()
            self.redirect("/login?next=" + self.request.uri)
            raise tornado.web.Finish()
        self.xsrf_token


class Login(Base):
    def get(self):
        self.render("login.html", error="", next=self.get_argument("next", "/"), xsrf=self.xsrf_token.decode())

    def post(self):
        name, password = self.get_body_argument("username", ""), self.get_body_argument("password", "")
        user = users().get(name)
        if user and verify(password, user.get("password", "")):
            self.set_secure_cookie("auth_user", name, secure=True, samesite="Lax")
            self.set_secure_cookie("auth_role", user.get("role", "user"), secure=True, samesite="Lax")
            dest = self.get_body_argument("next", "/")
            self.redirect(dest if dest.startswith("/") and not dest.startswith("//") else "/")
        else:
            self.set_status(401)
            self.render("login.html", error="账号或密码错误", next=self.get_argument("next", "/"), xsrf=self.xsrf_token.decode())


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


class API(Base):
    def get(self):
        if self.request.path == "/api/status":
            self.write({"ok": True, **UPDATE})
        elif self.request.path.startswith("/api/news"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.request.uri).query)
            try:
                import news_feed
                items = news_feed.get_macro_news(limit=min(max(int(q.get("limit", [30])[0]), 1), 100), force=q.get("force", ["0"])[0] == "1")
                self.write({"ok": True, "count": len(items), "items": items})
            except Exception as exc:
                self.set_status(500)
                self.write({"ok": False, "message": str(exc)})
        else:
            self.set_status(404)
            self.write({"ok": False})

    def post(self):
        if self.request.path != "/api/update":
            self.set_status(404)
            return
        if UPDATE["running"]:
            self.set_status(409)
            self.write({"ok": False, "message": "更新正在运行中"})
            return
        UPDATE["running"] = True
        threading.Thread(target=update_job, daemon=True).start()
        self.write({"ok": True, "message": "更新已启动"})


class Dashboard(Base, tornado.web.StaticFileHandler):
    def get(self, path="dashboard.html", include_body=True):
        if not path:
            path = "dashboard.html"
        return super().get(path, include_body=include_body)

    def set_extra_headers(self, path):
        self.set_header("Cache-Control", "no-cache")


def make_app():
    return tornado.web.Application([
        (r"/login", Login), (r"/api/(.*)", API),
        (r"/", Dashboard, {"path": str(BASE), "default_filename": "dashboard.html"}),
        (r"/(.*)", Dashboard, {"path": str(BASE)}),
    ], cookie_secret=os.environ["COOKIE_SECRET"], template_path=str(BASE), xsrf_cookies=True,
       xsrf_cookie_name="_xsrf_v2", xsrf_cookie_kwargs={"secure": True, "httponly": False, "samesite": "Lax"},
       login_url="/login", debug=False)


if __name__ == "__main__":
    app = make_app()
    app.listen(int(os.environ.get("PORT", "4321")), address="127.0.0.1", xheaders=True)
    tornado.ioloop.IOLoop.current().start()
