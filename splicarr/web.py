"""Optional single-admin interface for trusted networks."""

import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from . import subtitles
from .arr import Arr, disc_guess
from .config import APPS, options, read_preferences, settings
from .config import subtitles as subtitle_settings
from .disc import is_dvd
from .worker import (
    completed,
    reachable,
    request_id,
    request_lock,
    revision,
    save,
    sync_directory,
    ticket,
)

STATIC = Path(__file__).parent / "static"
FILES = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
PUBLIC = {"/app.css", "/icon.svg"}
COOKIE = "splicarr_session"
SESSION_SECONDS = 30 * 86400


def shown(item):
    # Keep download IDs, raw queue fields and credentials off the wire.
    fields = ("name", "playlist", "output", "done", "command", "submitting", "warnings")
    result = {k: item[k] for k in fields if k in item}
    if "parts" in item:
        result["parts"] = picked(item)
    return result


def picked(item):
    """Return the playlist of an item, or the list of them for a film split across discs."""
    return item.get("playlist") or [part["playlist"] for part in item["parts"]]


def load(file):
    """Return None when the worker removed the file after it was listed."""
    try:
        return json.loads(file.read_text()), file.stat().st_mtime
    except FileNotFoundError:
        return None, 0


def stage(job, cfg):
    """Name the step an active job is at, from what the worker has saved and staged so far."""
    if job["status"] != "active":
        return job["status"], None
    left = [item for item in job.get("items", []) if not item.get("done")]
    if any(item.get("submitting") for item in left):
        return "importing", None
    item = left[0] if left else {}
    try:
        # Anything but a finished MKV is still being written. DVDs also fill a folder of parts.
        found = (cfg.stage / job["id"]).rglob("*")
        files = [f for f in found if f.is_file() and f.suffix != ".mkv"]
        written = sum(f.stat().st_size for f in files)
    except FileNotFoundError:
        files = []
    if not files:
        if job.get("reason") or job.get("errors"):
            return "waiting", None
        return "importing" if "output" in item else "analyzing", None
    if "sourceSize" not in item:
        return "remuxing", None
    # The MKV ends up slightly smaller than its source, so this is an estimate.
    total = len(job["items"])
    share = min(written / item["sourceSize"], 0.99)
    return "remuxing", (total - len(left) + share) / total


def jobs(cfg):
    for app in APPS:
        name = app.lower()
        pending = {}
        for file in cfg.state.glob(f"requests/{name}-*.json"):
            request, stamp = load(file)
            if not request:
                continue
            request["requestId"] = request_id(request)
            live = load(cfg.state / (file.stem + ".json"))[0] or {}
            if live.get("lastRequestId") != request["requestId"]:
                pending[file.stem] = (request, stamp)
        preview = cfg.state / (name + ".preview.json")
        sources = []
        if preview.exists() and any(a.name == name for a in cfg.apps):
            sources.append((preview, True))
        sources.extend((p, False) for p in cfg.state.glob(name + "-*.json"))
        for file, dry in sources:
            data, updated = load(file)
            for job in (data if dry else [data]) if data else []:
                key = job["id"]
                version = revision(job)
                request = pending.get(key, ({}, 0))[0]
                if request:
                    if request.get("preview", request["action"] != "retry") != dry:
                        request = {}
                    elif request.get("revision", version) != version:
                        # Never display an earlier choice against a different release.
                        continue
                if job["status"] == "ignored" or dry and not (cfg.dry_run or request):
                    continue
                if request:
                    pending.pop(key)
                choices = job.get("choices") if job["status"] == "review" else None
                choosing = request.get("action") == "choose"
                picks = (request.get("items") if choosing else job.get("picks")) or []
                movie = request.get("movie") or job.get("movie") or {}
                # The titles on offer belong to the movie of the last check.
                same = movie.get("target") == (job.get("movie") or {}).get("target")
                status, progress = stage(job, cfg)
                yield {
                    "id": job["id"],
                    "revision": version,
                    "request": request.get("action"),
                    "requestId": request.get("requestId"),
                    "app": name,
                    "preview": dry,
                    "updated": updated,
                    "status": status,
                    "progress": progress,
                    "label": job["label"],
                    "reason": job.get("reason")
                    or ("Retrying after an error" if job.get("errors") else ""),
                    "items": [shown(i) for i in job.get("items", [])],
                    "replaces": job["raw"]["file"]["path"] if "raw" in job else None,
                    "choices": choices
                    and {
                        "names": [t["name"] for t in choices.get("targets", []) if same],
                        "playlists": choices.get("playlists", []),
                        "runtime": choices.get("runtime"),
                        "picks": {i["name"]: picked(i) for i in picks},
                        "movies": choices.get("movies"),
                        "movie": movie.get("target"),
                    },
                }

        # A preview can change or disappear before the next live poll.
        for key, (request, stamp) in pending.items():
            yield {
                "id": key,
                "app": name,
                "preview": request.get("preview", True),
                "revision": request.get("revision"),
                "request": request["action"],
                "requestId": request["requestId"],
                "status": "review",
                "label": request.get("label", "Pending decision"),
                "reason": "The original release is missing or has changed. Undo to withdraw this decision.",
                "updated": stamp,
                "items": [],
                "choices": None,
            }


def seconds(span):
    """Read a .NET time span such as 00:16:11 or 1.02:03:04."""
    match = re.match(r"(?:(\d+)\.)?(\d+):(\d+):(\d+)", span or "")
    if not match:
        return None
    days, hours, minutes, rest = (int(n or 0) for n in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + rest


def downloads(app, cfg):
    """List releases the worker has no record of yet. It can be busy with one disc for hours."""
    groups = app.queue()
    base = load(cfg.state / (app.app + ".baseline.json"))[0]
    known = {file.stem for file in cfg.state.glob(app.app + "-*.json")}
    known.update(base["excluded"] if base else ())
    for token, rows in groups.items():
        key, row = ticket(app.app, token), rows[0]
        guess = disc_guess(row)
        if key in known or not guess or not reachable(rows, app.endpoint.downloads):
            continue
        status, note = row.get("status"), row.get("errorMessage") or ""
        if completed(rows):
            # Dry runs report finished releases as previews. The first live poll excludes them.
            if cfg.dry_run or not base:
                continue
            status = "waiting"
        elif "stalled" in note:
            status = "stalled"
        elif status not in ("downloading", "queued", "paused", "failed"):
            status = "warning"
        size = row.get("size")
        yield {
            "id": key,
            "app": app.app,
            "preview": cfg.dry_run,
            "updated": time.time(),
            "status": status,
            "progress": 1 - row.get("sizeleft", size) / size if size else None,
            "size": size,
            "eta": seconds(row.get("timeleft")),
            "disc": guess,
            "label": row.get("title", "")[:120],
            "reason": note,
            "items": [],
        }


def subtitle_results(state):
    try:
        return subtitles.results(subtitle_settings(), state)
    except (OSError, ValueError, sqlite3.Error) as error:
        # A missing library must not hide the jobs.
        return {"on": True, "ok": 0, "files": [], "error": type(error).__name__}


def undo_subtitle(body):
    if not isinstance(body, dict):
        raise ValueError("Missing file")
    state = settings(allow_empty=True).state
    try:
        subtitles.undo(subtitle_settings(), state, body.get("path"), body.get("revision"))
    except sqlite3.Error:
        raise ValueError("Could not use the subtitle records. Refresh and try again.") from None
    return {"message": "Original subtitle put back. Splicarr leaves this file alone."}


def snapshot(errors):
    prefs = read_preferences()
    cfg = settings(prefs, allow_empty=True)
    values = options(prefs)
    polls = {}
    upcoming = []
    for endpoint in cfg.apps:
        ok = cfg.state / (endpoint.name + ".ok")
        polls[endpoint.name] = {
            "last": ok.stat().st_mtime if ok.exists() else None,
            "error": errors.get(endpoint.name),
            "skipped": int(ok.read_text() or 0) if ok.exists() else 0,
        }
        try:
            app = Arr(endpoint)
            app.timeout = 5
            upcoming.extend(downloads(app, cfg))
            polls[endpoint.name]["holding"] = app.holding()
        except Exception as error:  # noqa: BLE001 - an unreachable app must not hide saved jobs
            polls[endpoint.name]["error"] = errors.get(endpoint.name) or type(error).__name__
    # Read jobs last. A release the worker picked up meanwhile then shows once, as its job.
    rows = list(jobs(cfg))
    ids = {job["id"] for job in rows}
    rows.extend(job for job in upcoming if job["id"] not in ids)
    beat = cfg.state / "heartbeat"
    return {
        "values": values,
        "locked": [k for k in values if k in os.environ],
        "revision": prefs["revision"],
        "polls": polls,
        "healthy": beat.exists() and time.time() - beat.stat().st_mtime < 360,
        "free": shutil.disk_usage(cfg.stage).free,
        "jobs": sorted(rows, key=lambda j: j["updated"], reverse=True),
        "subtitles": subtitle_results(cfg.state),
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


def hold(body):
    """Have an app keep disc folders in its queue, or import them itself again."""
    body = body if isinstance(body, dict) else {}
    cfg = settings(allow_empty=True)
    endpoint = next((a for a in cfg.apps if a.name == body.get("app")), None)
    on = body.get("hold")
    if not endpoint or not isinstance(on, bool):
        raise ValueError("Choose a connected app.")
    name = endpoint.name.capitalize()
    try:
        app = Arr(endpoint)
        app.hold(on)
        if app.holding() != on:
            raise ValueError
    except (OSError, HTTPException, KeyError, AttributeError, ValueError, TypeError):
        raise ValueError(f"{name} did not confirm the change. Check the app and try again.") from None
    if on:
        return {"message": f"{name} now leaves disc folders to Splicarr."}
    return {"message": f"{name} imports disc folders by itself again."}


def act(body):
    """Serialize changes to requests with the worker taking them."""
    cfg = settings(allow_empty=True)
    with request_lock:
        return decide(cfg, body if isinstance(body, dict) else {})


def decide(cfg, body):
    action = body.get("action")

    if action == "undo":
        queued = next(
            (
                j
                for j in jobs(cfg)
                if j["id"] == body.get("id")
                and j["requestId"]
                and j["requestId"] == body.get("requestId")
            ),
            None,
        )
        if not queued:
            raise ValueError("This decision is no longer pending. Refresh to check its status.")
        file = cfg.state / "requests" / (queued["id"] + ".json")
        file.unlink()
        sync_directory(file.parent)
        return {"message": "Pending decision withdrawn."}

    def allowed(job):
        if action == "choose":
            return (
                job["choices"]
                and job["request"] in (None, "choose")
                and job["requestId"] == body.get("requestId")
            )
        if action == "approve":
            return job["status"] == "planned"
        return action == "retry" and job["status"] == "review" and not job["preview"]

    job = next(
        (
            j
            for j in jobs(cfg)
            if j["id"] == body.get("id") and j["revision"] == body.get("revision") and allowed(j)
        ),
        None,
    )
    record = {}
    if job:
        # Read the full record again. The browser never gets its internal IDs.
        file = job["app"] + ".preview.json" if job["preview"] else job["id"] + ".json"
        data = load(cfg.state / file)[0] or []
        record = next(
            (r for r in (data if job["preview"] else [data]) if r and r["id"] == job["id"]), {}
        )
    if (
        not record
        or revision(record) != body.get("revision")
        or [shown(i) for i in record.get("items", [])] != body.get("items")
    ):
        raise ValueError("This release changed. Refresh and check it again.")
    request = {
        "action": action,
        "requestId": secrets.token_hex(16),
        "revision": job["revision"],
        "preview": job["preview"],
        "label": job["label"],
    }
    if action in ("approve", "choose"):
        if not record.get("identity"):
            raise ValueError("Refresh this release before deciding.")
        request["identity"] = record["identity"]
    if action == "approve":
        request["items"] = record["items"]
    # Only an explicit answer counts. A page from before an update sends none.
    if action == "retry" and "raw" in record and body.get("replace") is True:
        request["confirmed"] = record["raw"]["file"]
    if action == "choose":
        request["choices"] = record.get("choices")
        if body.get("movie") is not None:
            request["movie"] = chosen_movie(record, body["movie"])
        else:
            request["items"] = chosen(record, body.get("picks"))
            if "movie" in record:
                request["movie"] = record["movie"]
    folder = cfg.state / "requests"
    folder.mkdir(mode=0o750, exist_ok=True)
    file = folder / (job["id"] + ".json")
    updating = action == "choose" and job["request"] == "choose"
    if file.exists() and not updating:
        raise ValueError("A decision is already queued. Undo it before choosing again.")
    save(file, request)
    choice = "Movie" if body.get("movie") is not None else "Playlist"
    done = {"approve": "Approved.", "retry": "Retry requested.", "choose": f"{choice} chosen."}
    when = "when Dry Run is off" if cfg.dry_run else "at the next poll"
    result = f"{choice} choice updated." if updating else done[action]
    return {"message": f"{result} It runs {when}."}


def chosen_movie(record, target):
    """Return the movie with this ID, but only if the worker offered it."""
    for movie in (record.get("choices") or {}).get("movies") or []:
        if movie["target"] == target:
            return {key: movie[key] for key in ("target", "name")}
    raise ValueError("Choose a listed movie.")


def chosen(record, picks):
    """Turn {name: playlist} into plan items, using only what the worker offered.

    A film split across discs has a list of playlists, in the order to join them.
    """
    offered = {"targets": [], "playlists": [], **(record.get("choices") or {})}
    films = {t["name"] for t in offered["targets"] if "episode" not in t}
    names = [t["name"] for t in offered["targets"]]
    playlists = {p["playlist"]: p.get("cut") for p in offered["playlists"]}
    if not isinstance(picks, dict) or not picks or any(name not in names for name in picks):
        raise ValueError("Choose a listed playlist.")
    lists = {n: p if n in films and isinstance(p, list) else [p] for n, p in picks.items()}
    used = [playlist for paths in lists.values() for playlist in paths]
    if not all(lists.values()) or any(
        not isinstance(playlist, str) or not playlists.get(playlist) for playlist in used
    ):
        raise ValueError("Choose a listed playlist.")
    if len(set(used)) != len(used):
        raise ValueError("Choose each playlist only once.")
    for paths in lists.values():
        if len(paths) > 1:
            if any(is_dvd(Path(path)) for path in paths):
                raise ValueError("DVD titles cannot be joined.")
            if len({Path(path).parents[1] for path in paths}) != len(paths):
                raise ValueError("Choose one playlist per disc.")

    def source(paths):
        found = [{"playlist": path, "cut": playlists[path]} for path in paths]
        return found[0] if len(found) == 1 else {"parts": found}

    return [
        {**t, **source(lists[t["name"]])} for t in offered["targets"] if t["name"] in lists
    ]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data, kind="application/json", headers=()):
        if kind == "application/json":
            data = json.dumps(data).encode()
        self.send_response(status)
        for header in headers:
            self.send_header(*header)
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

    def session(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def authorized(self):
        if self.server.sessions.valid(self.session()):
            return True
        if self.path.startswith("/api/"):
            self.reply(401, {"error": "Sign in required"})
        else:
            self.redirect("/login")
        return False

    def redirect(self, location, cookie=None):
        headers = [("Location", location)]
        if cookie:
            headers.append(("Set-Cookie", cookie))
        self.reply(303, b"", "text/plain", headers)

    def login_page(self, failed):
        page = (STATIC / "login.html").read_text()
        if failed:
            page = page.replace(
                "<!-- error -->",
                '<p class="error" role="alert">Incorrect username or password</p>',
            )
        self.reply(200, page.encode(), "text/html")

    def login(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError
            form = parse_qs(self.rfile.read(length).decode(), max_num_fields=4)
        except (ValueError, UnicodeDecodeError):
            return self.reply(400, {})
        username = form.get("username", [""])[0].encode()
        password = form.get("password", [""])[0].encode()
        # Compare both fields so a wrong username takes as long as a wrong password.
        good = hmac.compare_digest(username, b"admin") & hmac.compare_digest(
            password, self.server.password
        )
        if not good:
            time.sleep(1)
            return self.redirect("/login?failed")
        token = self.server.sessions.open()
        cookie = f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
        if form.get("remember"):
            cookie += f"; Max-Age={SESSION_SECONDS}"
        self.redirect("/", cookie)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/login":
            return self.login_page(query == "failed")
        if path == "/logout":
            self.server.sessions.close(self.session())
            return self.redirect("/login", f"{COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        if self.path not in PUBLIC and not self.authorized():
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
        if self.path == "/login":
            return self.login()
        if not self.authorized():
            return
        if self.path not in ("/api/settings", "/api/test", "/api/hold", "/api/jobs", "/api/subtitles"):
            return self.reply(404, {})
        if (
            self.headers.get("X-Splicarr") != "1"
            or self.headers.get_content_type() != "application/json"
        ):
            return self.reply(403, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1_000_000:
                raise ValueError("Invalid request length")
            body = json.loads(self.rfile.read(length))
            if self.path == "/api/test":
                result = change(body, test=True)
            elif self.path == "/api/hold":
                result = hold(body)
            elif self.path == "/api/subtitles":
                result = undo_subtitle(body)
            else:
                with self.server.mutex:
                    result = act(body) if self.path == "/api/jobs" else change(body)
                self.server.wake.set()
        except ValueError as error:
            return self.reply(400, {"error": str(error)})
        except OSError:
            return self.reply(500, {"error": "Cannot access settings. Check permissions."})
        self.reply(200, result)


class Sessions:
    """Signed-in browsers, keyed by random token, kept in memory."""

    # shortcut: sessions live in memory, so a restart signs everyone out; persist them if that annoys.
    def __init__(self):
        self.expiry = {}
        self.lock = threading.Lock()

    def open(self):
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            self.expiry = {t: e for t, e in self.expiry.items() if e > now}
            self.expiry[token] = now + SESSION_SECONDS
        return token

    def valid(self, token):
        with self.lock:
            return self.expiry.get(token, 0) > time.time()

    def close(self, token):
        with self.lock:
            self.expiry.pop(token, None)


class Server(ThreadingHTTPServer):
    def __init__(self, address, password, wake, errors):
        if len(password) < 12 or not password.isascii() or not password.isprintable():
            raise ValueError("Web password must be at least 12 printable ASCII characters")
        self.password = password.encode()
        self.sessions = Sessions()
        self.wake = wake
        self.errors = errors
        self.mutex = threading.Lock()
        super().__init__(address, Handler)

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(15)
        return conn, address
