"""Optional single-admin interface for trusted networks."""

import base64
import hmac
import json
import os
import shutil
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .arr import Arr
from .config import APPS, options, read_preferences, settings
from .worker import save

STATIC = Path(__file__).parent / "static"
FILES = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


def shown(item):
    # Keep download IDs, raw queue fields and credentials off the wire.
    fields = ("name", "playlist", "output", "done", "command", "submitting", "warnings")
    return {k: item[k] for k in fields if k in item}


def load(file):
    """Return None when the worker removed the file after it was listed."""
    try:
        return json.loads(file.read_text()), file.stat().st_mtime
    except FileNotFoundError:
        return None, 0


def jobs(cfg):
    for app in APPS:
        name = app.lower()
        preview = cfg.state / (name + ".preview.json")
        sources = []
        if preview.exists() and any(a.name == name for a in cfg.apps):
            sources.append((preview, True))
        sources.extend((p, False) for p in cfg.state.glob(name + "-*.json"))
        for file, dry in sources:
            data, updated = load(file)
            for job in (data if dry else [data]) if data else []:
                request = load(cfg.state / "requests" / (job["id"] + ".json"))[0] or {}
                action = request.get("action")
                approved = dry and action == "approve"
                if job["status"] == "ignored" or dry and not (cfg.dry_run or approved):
                    continue
                yield {
                    "id": job["id"],
                    "request": action if approved or not dry and action == "retry" else None,
                    "app": name,
                    "preview": dry,
                    "updated": updated,
                    "status": job["status"],
                    "label": job["label"],
                    "reason": job.get("reason", ""),
                    "items": [shown(i) for i in job.get("items", [])],
                }


def snapshot(errors):
    prefs = read_preferences()
    cfg = settings(prefs, allow_empty=True)
    values = options(prefs)
    polls = {}
    for endpoint in cfg.apps:
        ok = cfg.state / (endpoint.name + ".ok")
        polls[endpoint.name] = {
            "last": ok.stat().st_mtime if ok.exists() else None,
            "error": errors.get(endpoint.name),
            "skipped": int(ok.read_text() or 0) if ok.exists() else 0,
        }
    beat = cfg.state / "heartbeat"
    return {
        "values": values,
        "locked": [k for k in values if k in os.environ],
        "revision": prefs["revision"],
        "polls": polls,
        "healthy": beat.exists() and time.time() - beat.stat().st_mtime < 360,
        "free": shutil.disk_usage(cfg.stage).free,
        "jobs": sorted(jobs(cfg), key=lambda j: j["updated"], reverse=True),
    }


def change(body, test=False):
    prefs = read_preferences()
    if not isinstance(body, dict) or prefs["revision"] != body.get("revision"):
        raise ValueError("Settings changed. Reload before saving.")
    updates = body.get("changes")
    if not isinstance(updates, dict) or not updates and not test:
        raise ValueError("Missing settings")
    previous = options(prefs)
    allowed = set(previous) - set(os.environ)
    for name in APPS:
        if name + "_URL" in allowed:
            allowed.add(name + "_KEY")
    for key, value in updates.items():
        if key not in allowed or not isinstance(value, str) or len(value) > 2048:
            raise ValueError("Unknown, locked or invalid setting")
        prefs[key] = value.strip()
    for name in APPS:
        url = name + "_URL"
        key = name + "_KEY"
        if url in allowed and prefs.get(url):
            if previous[url] != prefs[url] and not updates.get(key, "").strip():
                raise ValueError("Enter an API key for the new URL.")
            if (
                not prefs.get(key)
                or not prefs[key].isascii()
                or not prefs[key].isprintable()
                or " " in prefs[key]
            ):
                raise ValueError("Enter a valid API key.")
        elif url in updates and not prefs[url]:
            prefs.pop(key, None)
    cfg = settings(prefs, allow_empty=True)
    if test:
        endpoint = next((a for a in cfg.apps if a.name == body.get("app")), None)
        if not endpoint:
            raise ValueError("Enter the app URL and API key.")
        try:
            result = Arr(endpoint).api("system/status")
            if result["appName"].lower() != endpoint.name:
                raise ValueError
        except (OSError, HTTPException, KeyError, AttributeError, ValueError, TypeError):
            raise ValueError("Connection failed. Check the app, URL and API key.") from None
        return {"message": "Connection successful"}
    if (
        previous["DRY_RUN"].lower() == "true"
        and not cfg.dry_run
        and body.get("confirmLive") is not True
    ):
        raise ValueError("Confirm live imports first.")
    for endpoint in cfg.apps:
        baseline = cfg.state / (endpoint.name + ".baseline.json")
        if (
            baseline.exists()
            and json.loads(baseline.read_text())["url"] != endpoint.url + "/api/v3/"
        ):
            raise ValueError("This app has live jobs bound to another URL. Check its state first.")
    folder = cfg.state / "private"
    folder.mkdir(mode=0o700, exist_ok=True)
    prefs["revision"] += 1
    save(folder / "settings.json", prefs)
    return {"message": "Saved. Changes apply at the next poll."}


def act(body):
    """Leave a request for the worker, which owns the job records."""
    cfg = settings(allow_empty=True)
    action = body.get("action") if isinstance(body, dict) else None
    wanted = {"approve": (True, "planned"), "retry": (False, "review")}.get(str(action))
    listed = [j for j in jobs(cfg) if (j["preview"], j["status"]) == wanted]
    job = next((j for j in listed if j["id"] == body.get("id")), None)
    if not job or job["items"] != body.get("items"):
        raise ValueError("This release changed. Refresh and check it again.")
    request = {"action": action}
    if action == "approve":
        plans = load(cfg.state / (job["app"] + ".preview.json"))[0] or []
        plan = next((p for p in plans if p["id"] == job["id"]), {}).get("items", [])
        if [shown(i) for i in plan] != body["items"]:
            raise ValueError("This release changed. Refresh and check it again.")
        request["items"] = plan
    folder = cfg.state / "requests"
    folder.mkdir(mode=0o750, exist_ok=True)
    save(folder / (job["id"] + ".json"), request)
    done = "Approved." if action == "approve" else "Retry requested."
    when = "when Dry Run is off" if cfg.dry_run else "at the next poll"
    return {"message": f"{done} It runs {when}."}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, kind="application/json"):
        if kind == "application/json":
            data = json.dumps(data).encode()
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Splicarr"')
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        supplied = self.headers.get("Authorization", "").encode("latin1")
        if hmac.compare_digest(supplied, self.server.authorization):
            return True
        self.reply(401, {"error": "Sign in required"})
        return False

    def do_GET(self):
        if not self.authorized():
            return
        if self.path in FILES:
            name, kind = FILES[self.path]
            file = STATIC / name
            if name == "icon.svg" and not file.exists():
                file = STATIC.parents[1] / name
            self.reply(200, file.read_bytes(), kind)
        elif self.path == "/api/state":
            self.reply(200, snapshot(self.server.errors))
        else:
            self.reply(404, {})

    def do_POST(self):
        if not self.authorized():
            return
        if self.path not in ("/api/settings", "/api/test", "/api/jobs"):
            return self.reply(404, {})
        if (
            self.headers.get("X-Splicarr") != "1"
            or self.headers.get_content_type() != "application/json"
        ):
            return self.reply(403, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32768:
                raise ValueError("Invalid request length")
            body = json.loads(self.rfile.read(length))
            if self.path == "/api/test":
                result = change(body, test=True)
            else:
                with self.server.mutex:
                    result = act(body) if self.path == "/api/jobs" else change(body)
                self.server.wake.set()
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        except OSError:
            return self.reply(500, {"error": "Cannot access settings. Check permissions."})
        self.reply(200, result)


class Server(ThreadingHTTPServer):
    def __init__(self, address, password, wake, errors):
        if len(password) < 12 or not password.isascii() or not password.isprintable():
            raise ValueError("Web password must be at least 12 printable ASCII characters")
        self.authorization = b"Basic " + base64.b64encode(("admin:" + password).encode())
        self.wake = wake
        self.errors = errors
        self.mutex = threading.Lock()
        super().__init__(address, Handler)

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(15)
        return conn, address
