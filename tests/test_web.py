import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import patch

from splicarr import subtitles
from splicarr.__main__ import main
from splicarr.arr import Arr
from splicarr.config import settings
from splicarr.config import subtitles as subtitle_settings
from splicarr.web import Server
from splicarr.worker import ticket

HOLDING = Arr.holding


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        env = {}
        for key in ("DOWNLOADS", "STATE", "STAGE"):
            (root / key).mkdir()
            env[key] = str(root / key)
        self.state = root / "STATE"
        ctx = patch.dict(os.environ, env, clear=True)
        ctx.start()
        self.addCleanup(ctx.stop)
        self.queue = {}
        for name, method in (("queue", lambda app: self.queue), ("holding", lambda app: False)):
            ctx = patch.object(Arr, name, method)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.wake = threading.Event()
        self.server = Server(("127.0.0.1", 0), "example-test-only", self.wake, {})
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        res = self.login("admin", "example-test-only")
        self.assertEqual(res.getheader("Location"), "/")
        self.cookie = res.getheader("Set-Cookie").split(";")[0]
        self.headers = {
            "Cookie": self.cookie,
            "Content-Type": "application/json",
            "X-Splicarr": "1",
        }
        self.app = {"SONARR_URL": "https://sonarr.example.invalid/base", "SONARR_KEY": "test-only"}

    def login(self, username, password, remember=False):
        form = {"username": username, "password": password}
        if remember:
            form["remember"] = "1"
        client = HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(client.close)
        client.request(
            "POST",
            "/login",
            urlencode(form),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        res = client.getresponse()
        res.read()
        self.assertEqual(res.status, 303)
        return res

    def test_password_from_environment_or_file(self):
        file = self.state / "web"
        file.write_text("from-the-file\n")
        env = {"WEB_PORT": "8790", "WEB_PASSWORD_FILE": str(file)}
        for value, expected in (("from-the-env", "from-the-env"), ("", "from-the-file")):
            with (
                patch.dict(os.environ, env | {"WEB_PASSWORD": value}),
                patch("sys.argv", ["splicarr"]),
                patch("splicarr.__main__.Server", side_effect=ValueError) as server,
                self.assertRaises(ValueError),
            ):
                main()
            self.assertEqual(server.call_args.args[1], expected)

    def request(self, path, body=None, expected=200, headers=None):
        client = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            client.request(
                "GET" if body is None else "POST",
                path,
                None if body is None else json.dumps(body),
                self.headers if headers is None else headers,
            )
            res = client.getresponse()
            raw = res.read()
            self.assertEqual(res.status, expected, raw[:100])
            self.assertEqual(res.getheader("Cache-Control"), "no-store")
            return (
                json.loads(raw)
                if res.getheader("Content-Type").startswith("application/json")
                else raw
            )
        finally:
            client.close()


class InterfaceTests(WebTests):
    def test_authentication_assets_and_request_guard(self):
        for path in ("/", "/app.js"):
            self.request(path, headers={}, expected=303)
            self.assertTrue(self.request(path))
        for path in ("/login", "/app.css", "/icon.svg"):
            self.assertTrue(self.request(path, headers={}))
        self.assertEqual(self.request("/api/state", headers={}, expected=401)["error"], "Sign in required")
        self.assertTrue(self.request("/api/state"))
        self.request("/../private/settings.json", expected=404)
        self.request(
            "/api/settings",
            {},
            headers={"Cookie": self.cookie},
            expected=403,
        )
        with self.assertRaises(ValueError):
            Server(("127.0.0.1", 0), "short", self.wake, {})

    def test_login_page_sessions_and_logout(self):
        with patch("splicarr.web.time.sleep"):
            for username, password in (("admin", "wrong-password-x"), ("Admin", "example-test-only")):
                res = self.login(username, password)
                self.assertEqual(res.getheader("Location"), "/login?failed")
                self.assertIsNone(res.getheader("Set-Cookie"))
        self.assertIn(b"Incorrect username or password", self.request("/login?failed", headers={}))
        self.assertNotIn(b"Incorrect", self.request("/login", headers={}))
        self.assertNotIn("Max-Age", self.login("admin", "example-test-only").getheader("Set-Cookie"))
        cookie = self.login("admin", "example-test-only", remember=True).getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        self.request("/logout", headers={"Cookie": self.cookie}, expected=303)
        self.request("/api/state", headers={"Cookie": self.cookie}, expected=401)
        self.request("/api/state", headers={"Cookie": cookie.split(";")[0]})

    def test_first_run_and_key_redaction(self):
        initial = self.request("/api/state")
        self.assertEqual(initial["values"]["DRY_RUN"], "true")
        self.assertEqual(initial["polls"], {})
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        self.assertTrue(self.wake.is_set())
        cfg = settings()
        self.assertEqual(cfg.apps[0].secret, "test-only")
        self.assertEqual(cfg.apps[0].url, self.app["SONARR_URL"])
        self.assertNotIn("test-only", repr(cfg))
        self.assertEqual((self.state / "private").stat().st_mode & 0o077, 0)
        result = self.request("/api/state")
        self.assertNotIn("test-only", json.dumps(result))
        self.assertNotIn("SONARR_KEY", result["values"])
        self.request("/api/settings", {"revision": 1, "changes": {"SONARR_URL": ""}})
        self.assertNotIn("test-only", (self.state / "private/settings.json").read_text())

    def test_test_connection_never_saves_or_forwards_key_to_new_url(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        with patch("splicarr.arr.Arr.api", return_value={"appName": "Sonarr"}) as api:
            body = {
                "revision": 1,
                "changes": {"SONARR_URL": "https://other.invalid"},
                "app": "sonarr",
            }
            self.request("/api/test", body, expected=400)
            api.assert_not_called()
            body["changes"]["SONARR_KEY"] = "different"
            self.request("/api/test", body)
            api.assert_called_once_with("system/status")
            self.assertEqual(settings().apps[0].secret, "test-only")
            self.assertEqual(settings().apps[0].url, self.app["SONARR_URL"])

    def test_environment_locked_and_input_validated(self):
        with patch.dict(
            os.environ, {"RADARR_URL": "https://radarr.example.invalid", "DRY_RUN": "true"}
        ):
            for key, value in (
                ("DRY_RUN", "false"),
                ("RADARR_URL", "http://other.invalid"),
                ("RADARR_KEY", "x"),
                ("STATE", "/other"),
                ("POLL_SECONDS", "0"),
                ("SONARR_URL", "https://other.invalid"),
            ):
                self.request(
                    "/api/settings", {"revision": 0, "changes": {key: value}}, expected=400
                )
        self.assertFalse(self.wake.is_set())

    def test_live_requires_confirmation_and_current_revision(self):
        body = {"revision": 0, "changes": {**self.app, "DRY_RUN": "false"}}
        self.request("/api/settings", body, expected=400)
        self.request("/api/settings", {**body, "confirmLive": True})
        self.assertFalse(settings().dry_run)
        self.request(
            "/api/settings", {"revision": 0, "changes": {"POLL_SECONDS": "123"}}, expected=400
        )
        self.request(
            "/api/settings", {"revision": 1, "changes": {"POLL_SECONDS": "123", "DRY_RUN": "true"}}
        )
        self.assertTrue(settings().dry_run)
        self.assertEqual(settings().poll_seconds, 123)

    def test_queue_redaction_and_preview_visibility(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        job = {
            "id": "sonarr-demo",
            "status": "review",
            "label": "Example",
            "reason": "multiple cuts",
            "token": "private-id",
            "identity": ["private-id"],
            "items": [{"name": "Film", "playlist": "/downloads/sample", "target": 5}],
        }
        (self.state / "sonarr.preview.json").write_text(json.dumps([job]))
        (self.state / "radarr-demo.json").write_text(
            json.dumps(dict(job, id="radarr-demo", status="complete"))
        )
        rows = self.request("/api/state")["jobs"]
        self.assertEqual(len(rows), 2)
        self.assertNotIn("private-id", json.dumps(rows))
        self.assertNotIn("target", json.dumps(rows))
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            self.assertEqual(len(self.request("/api/state")["jobs"]), 1)

    def test_review_actions_leave_requests_for_the_worker(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        self.wake.clear()
        raw = {"name": "Film", "playlist": "/downloads/sample", "target": 5}
        plan = {
            "id": "sonarr-a",
            "status": "planned",
            "label": "Example",
            "items": [raw],
            "identity": ["preview-id"],
        }
        held = {"id": "sonarr-b", "status": "review", "label": "Held", "items": []}
        (self.state / "sonarr.preview.json").write_text(json.dumps([plan]))
        (self.state / "sonarr-b.json").write_text(json.dumps(held))
        shown = [{"name": "Film", "playlist": "/downloads/sample"}]
        versions = {j["id"]: j["revision"] for j in self.request("/api/state")["jobs"]}
        approve = {
            "id": "sonarr-a",
            "action": "approve",
            "items": shown,
            "revision": versions["sonarr-a"],
        }
        for bad in (
            [],
            {**approve, "id": "../private/settings"},
            {**approve, "id": ["sonarr-a"]},
            {**approve, "id": "sonarr-b"},
            {**approve, "action": "retry"},
            {**approve, "action": ["approve"]},
            {**approve, "items": [{"name": "Film", "playlist": "/downloads/older"}]},
        ):
            self.request("/api/jobs", bad, expected=400)
        self.assertFalse((self.state / "requests").exists())
        self.request("/api/jobs", approve, headers={}, expected=401)
        self.assertIn("Dry Run is off", self.request("/api/jobs", approve)["message"])
        self.request(
            "/api/jobs",
            {"id": "sonarr-b", "action": "retry", "items": [], "revision": versions["sonarr-b"]},
        )
        self.assertTrue(self.wake.is_set())
        saved = json.loads((self.state / "requests/sonarr-a.json").read_text())
        self.assertEqual(saved["action"], "approve")
        self.assertEqual(saved["items"], [raw])
        self.assertEqual(saved["identity"], ["preview-id"])
        rows = {j["id"]: j["request"] for j in self.request("/api/state")["jobs"]}
        self.assertEqual(rows, {"sonarr-a": "approve", "sonarr-b": "retry"})
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            self.assertEqual(len(self.request("/api/state")["jobs"]), 2)
            (self.state / "requests/sonarr-a.json").unlink()
            self.assertEqual(len(self.request("/api/state")["jobs"]), 1)

    def test_undo_withdraws_only_the_selected_pending_decision(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        plan = {
            "id": "sonarr-a",
            "status": "planned",
            "label": "Example",
            "items": [],
            "identity": ["private-queue-id"],
        }
        preview = self.state / "sonarr.preview.json"
        preview.write_text(json.dumps([plan]))
        job = self.request("/api/state")["jobs"][0]
        approve = {**job, "action": "approve"}
        self.request("/api/jobs", approve)
        self.request("/api/jobs", approve, expected=400)
        queued = self.request("/api/state")["jobs"][0]
        undo = {"id": job["id"], "action": "undo", "requestId": queued["requestId"]}
        self.request("/api/jobs", {**undo, "id": "../private/settings"}, expected=400)
        self.request("/api/jobs", {**undo, "requestId": None}, expected=400)
        self.request("/api/jobs", undo)
        self.assertFalse((self.state / "requests/sonarr-a.json").exists())
        self.assertEqual(json.loads(preview.read_text()), [plan])
        self.request("/api/jobs", approve)
        # The same job and same choice can have a different pending decision.
        self.request("/api/jobs", undo, expected=400)
        new = self.request("/api/state")["jobs"][0]
        self.assertNotEqual(queued["requestId"], new["requestId"])
        self.assertEqual(new["request"], "approve")
        for snapshot in ([dict(plan, identity=["different"])], []):
            preview.write_text(json.dumps(snapshot))
            jobs = self.request("/api/state")["jobs"]
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["status"], "review")
            self.assertEqual(jobs[0]["requestId"], new["requestId"])
            self.assertNotIn("private-queue-id", json.dumps(jobs))
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            self.request("/api/jobs", {**undo, "requestId": new["requestId"]})
            self.assertFalse(self.request("/api/state")["jobs"])

    def test_undo_retry_preserves_the_live_hold(self):
        held = {"id": "radarr-b", "status": "review", "label": "Held", "items": []}
        file = self.state / "radarr-b.json"
        file.write_text(json.dumps(held))
        job = self.request("/api/state")["jobs"][0]
        self.request("/api/jobs", {**job, "action": "retry"})
        queued = self.request("/api/state")["jobs"][0]
        self.request("/api/jobs", {**queued, "action": "undo"})
        self.assertEqual(json.loads(file.read_text()), held)
        self.assertIsNone(self.request("/api/state")["jobs"][0]["request"])
        self.request("/api/jobs", {**queued, "action": "undo"}, expected=400)

    def test_choose_accepts_only_offered_playlists(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        targets = [{"name": f"Show - S01E0{n}", "target": 5, "episode": n} for n in (1, 2)]
        cuts = [{"playlist": f"/downloads/{n}", "seconds": 60, "clips": 1, "cut": n} for n in "ab"]
        offered = {"targets": targets, "playlists": cuts}
        held = {
            "id": "sonarr-a",
            "status": "review",
            "label": "Example",
            "choices": offered,
            "identity": ["original"],
        }
        (self.state / "sonarr.preview.json").write_text(json.dumps([held]))
        job = self.request("/api/state")["jobs"][0]
        shown = job["choices"]
        self.assertEqual(shown["names"], ["Show - S01E01", "Show - S01E02"])
        self.assertNotIn("episode", json.dumps(shown))
        first, second = shown["names"]
        body = {"id": "sonarr-a", "action": "choose", "items": [], "revision": job["revision"]}
        # A refresh can change the target without changing any displayed names or paths.
        targets[1]["episode"] = 42
        (self.state / "sonarr.preview.json").write_text(json.dumps([held]))
        self.request("/api/jobs", {**body, "picks": {second: "/downloads/a"}}, expected=400)
        body["revision"] = self.request("/api/state")["jobs"][0]["revision"]
        for picks in (
            None,
            {},
            {first: "/etc/passwd"},
            {first: ["/downloads/a"]},
            {"Other": "/downloads/a"},
            {first: "/downloads/a", second: "/downloads/a"},
        ):
            self.request("/api/jobs", {**body, "picks": picks}, expected=400)
        self.assertFalse((self.state / "requests").exists())
        self.request("/api/jobs", {**body, "picks": {second: "/downloads/a"}})
        saved = json.loads((self.state / "requests/sonarr-a.json").read_text())
        self.assertEqual(saved["items"], [{**targets[1], "playlist": "/downloads/a", "cut": "a"}])
        self.assertEqual(saved["choices"], offered)
        self.assertEqual(saved["identity"], ["original"])
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            job = self.request("/api/state")["jobs"][0]
        self.assertEqual(job["request"], "choose")
        self.assertEqual(job["choices"]["picks"], {second: "/downloads/a"})
        update = {**body, "picks": {second: "/downloads/b"}, "requestId": job["requestId"]}
        self.request("/api/jobs", update)
        self.request("/api/jobs", update, expected=400)
        self.request("/api/jobs", {**job, "action": "undo"}, expected=400)
        changed = self.request("/api/state")["jobs"][0]
        self.assertEqual(changed["choices"]["picks"], {second: "/downloads/b"})
        self.assertNotEqual(changed["requestId"], job["requestId"])
        self.request("/api/jobs", {**changed, "action": "undo"})
        self.request("/api/jobs", update, expected=400)
        self.assertEqual(self.request("/api/state")["jobs"][0]["choices"]["picks"], {})

    def download(self, token="private-id", name="BR-DISK", source="bluray", **fields):
        row = {
            "title": "Film 1994 1080p Blu-ray AVC",
            "status": "downloading",
            "size": 40_000_000_000,
            "sizeleft": 30_000_000_000,
            "timeleft": "1.00:16:11",
            "downloadId": token,
            "quality": {"quality": {"name": name, "source": source}},
            **fields,
        }
        self.queue[token] = [row]
        return row

    def listed(self):
        return {j["label"]: j for j in self.request("/api/state")["jobs"]}

    def test_download_is_listed_once_from_start_to_job(self):
        live = {"RADARR_URL": "http://radarr.invalid", "DRY_RUN": "false"}
        key = self.state / "key"
        key.write_text("test-only")
        with patch.dict(os.environ, {**live, "RADARR_KEY_FILE": str(key)}):
            row = self.download()
            (job,) = self.request("/api/state")["jobs"]
            self.assertEqual((job["status"], job["disc"]), ("downloading", "likely"))
            self.assertEqual((job["progress"], job["eta"]), (0.25, 87371))
            self.assertNotIn("private-id", json.dumps(job))
            for fields, status in (
                ({"status": "paused", "timeleft": None}, "paused"),
                ({"status": "warning", "errorMessage": "The download is stalled"}, "stalled"),
                ({"status": "warning", "errorMessage": "Missing files"}, "warning"),
                ({"status": "queued", "size": 0, "sizeleft": 0}, "queued"),
            ):
                with self.subTest(status=status):
                    self.download(**fields)
                    (job,) = self.request("/api/state")["jobs"]
                    self.assertEqual(job["status"], status)

            row.update(status="completed", sizeleft=0, outputPath="/elsewhere/film")
            self.queue["private-id"] = [row]
            base = {"url": "http://radarr.invalid/api/v3/", "excluded": []}
            baseline = self.state / "radarr.baseline.json"
            # The first live poll leaves finished downloads alone, so nothing may promise otherwise.
            row["outputPath"] = os.environ["DOWNLOADS"] + "/film"
            self.assertFalse(self.listed())
            baseline.write_text(json.dumps(base))
            (job,) = self.request("/api/state")["jobs"]
            self.assertEqual(job["status"], "waiting")
            row["outputPath"] = "/elsewhere/film"
            self.assertFalse(self.listed())
            row["outputPath"] = os.environ["DOWNLOADS"] + "/film"

            saved = {"id": ticket("radarr", "private-id"), "label": row["title"], "items": []}
            file = self.state / (saved["id"] + ".json")
            for status, count in (("waiting", 1), ("review", 1), ("ignored", 0)):
                file.write_text(json.dumps({**saved, "status": status}))
                self.assertEqual(len(self.request("/api/state")["jobs"]), count)
            file.unlink()
            baseline.write_text(json.dumps({**base, "excluded": [saved["id"]]}))
            self.assertFalse(self.listed())

    def test_only_downloads_that_can_be_discs_are_listed(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        # Qualities as Sonarr 4 and Radarr 7 report them.
        for title, name, source, guess in (
            ("Film 2001 1080p Blu-ray VC-1 TrueHD 5.1", "BR-DISK", "bluray", "likely"),
            ("Show S02 1080p Blu-ray AVC DTS-HD MA 5.1", "Bluray-1080p", "bluray", "possible"),
            ("Show S01 BDMV", "Unknown", "unknown", "possible"),
            ("Show.S01.1080p.BluRay.x264-GRP", "Bluray-1080p", "bluray", None),
            ("Show.S01.1080p.BluRay.REMUX.AVC-GRP", "Bluray-1080p Remux", "blurayRaw", None),
            ("Film.2001.1080p.BluRay.REMUX.AVC-GRP", "Remux-1080p", "bluray", None),
            ("Show S01 NTSC DVD9 MPEG-2", "DVD", "dvd", "possible"),
            ("Film (2010) DVD5-GRP", "DVD-R", "dvd", "possible"),
            ("Film.2010.DVDRip.XviD-GRP", "DVD", "dvd", None),
            ("Show.S01.1080p.AMZN.WEB-DL.H.264-GRP", "WEBDL-1080p", "web", None),
            ("Show S01 1080p", "HDTV-1080p", "television", None),
            ("Film.2001.mkv", "Unknown", "unknown", None),
        ):
            with self.subTest(title=title):
                self.queue.clear()
                self.download(title=title, name=name, source=source)
                self.assertEqual(self.listed().get(title, {}).get("disc"), guess)

    def test_unreachable_app_keeps_saved_jobs_and_reports_the_error(self):
        self.request("/api/settings", {"revision": 0, "changes": self.app})
        held = {"id": "sonarr-a", "status": "review", "label": "Held", "items": []}
        (self.state / "sonarr-a.json").write_text(json.dumps(held))
        with patch.object(Arr, "queue", side_effect=TimeoutError):
            state = self.request("/api/state")
        self.assertEqual([j["label"] for j in state["jobs"]], ["Held"])
        self.assertEqual(state["polls"]["sonarr"]["error"], "TimeoutError")


class HoldTests(WebTests):
    """Disc folders wait in the app's queue while it takes them for still unpacking."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(Arr, "holding", HOLDING))
        config = self.config = {"id": 7, "downloadClientWorkingFolders": "_UNPACK_|_FAILED_|_MINE_"}
        self.saves = True
        case = self

        class App(BaseHTTPRequestHandler):
            def answer(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(config).encode())

            def do_GET(self):
                case.assertEqual(self.path, "/api/v3/config/downloadclient")
                self.answer()

            def do_PUT(self):
                case.assertEqual(self.path, "/api/v3/config/downloadclient/7")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if case.saves:
                    config.update(body)
                self.answer()

            def log_message(self, *args):
                pass

        self.fake = HTTPServer(("127.0.0.1", 0), App)
        self.addCleanup(self.fake.server_close)
        thread = threading.Thread(target=self.fake.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.fake.shutdown)
        url = f"http://127.0.0.1:{self.fake.server_port}"
        changes = {"RADARR_URL": url, "RADARR_KEY": "test-only"}
        self.request("/api/settings", {"revision": 0, "changes": changes})

    def hold(self, on, expected=200):
        return self.request("/api/hold", {"app": "radarr", "hold": on}, expected=expected)

    def shown(self):
        return self.request("/api/state")["polls"]["radarr"]["holding"]

    def folders(self):
        return self.config["downloadClientWorkingFolders"].split("|")

    def test_hold_and_stop_keep_the_other_folders(self):
        self.assertIs(self.shown(), False)
        for _ in range(2):
            self.assertIn("leaves disc folders", self.hold(True)["message"])
            self.assertEqual(self.folders(), ["_UNPACK_", "_FAILED_", "_MINE_", "BDMV", "VIDEO_TS"])
        self.assertIs(self.shown(), True)
        for _ in range(2):
            self.assertIn("by itself again", self.hold(False)["message"])
            self.assertEqual(self.folders(), ["_UNPACK_", "_FAILED_", "_MINE_"])
        self.assertIs(self.shown(), False)

    def test_one_of_two_folders_does_not_count(self):
        self.config["downloadClientWorkingFolders"] = "BDMV"
        self.assertIs(self.shown(), False)
        self.hold(True)
        self.assertEqual(self.folders(), ["BDMV", "VIDEO_TS"])

    def test_the_list_never_gets_an_empty_name(self):
        # Every folder starts with an empty name, so the app would import nothing.
        self.config["downloadClientWorkingFolders"] = "BDMV|VIDEO_TS"
        self.hold(False)
        self.assertEqual(self.folders(), ["_UNPACK_", "_FAILED_"])
        self.config["downloadClientWorkingFolders"] = None
        self.hold(True)
        self.assertEqual(self.folders(), ["BDMV", "VIDEO_TS"])

    def test_app_that_does_not_keep_the_change(self):
        self.saves = False
        self.assertIn("did not confirm", self.hold(True, expected=400)["error"])

    def test_app_that_is_down(self):
        with patch.object(Arr, "api", side_effect=TimeoutError):
            self.assertIn("did not confirm", self.hold(True, expected=400)["error"])

    def test_bad_requests_change_nothing(self):
        before = dict(self.config)
        for body in ({}, [], {"app": "radarr"}, {"app": "radarr", "hold": 1}, {"app": "sonarr", "hold": True}):
            self.request("/api/hold", body, expected=400)
        self.request("/api/hold", {"app": "radarr", "hold": True}, headers={}, expected=401)
        self.request("/api/hold", {"app": "radarr", "hold": True}, headers={"Cookie": self.cookie}, expected=403)
        self.assertEqual(self.config, before)


class SubtitleTests(WebTests):
    def setUp(self):
        super().setUp()
        self.library = self.state.parent / "library"
        self.season = self.library / "Example Show/Season 01"
        self.season.mkdir(parents=True)
        self.enterContext(redirect_stdout(StringIO()))
        self.mode("fix")
        self.work = subtitles.Checker(self.state, fix=True)
        self.addCleanup(self.work.db.close)

    def mode(self, name):
        os.environ.update(SUBTITLES=name, LIBRARY=str(self.library))

    def add(self, episode, status, detail="", downloads=0, folder=None):
        """A checked file. A repaired one holds "moved" and its original "first"."""
        folder = folder or self.season
        folder.mkdir(parents=True, exist_ok=True)
        video, sub = folder / f"{episode}.mkv", folder / f"{episode}.en.srt"
        video.touch()
        sub.write_text("first")
        if status == "fixed":
            self.work.replace(sub, b"moved")
        self.work.record(video, sub, status, detail, downloads)
        return sub

    def results(self):
        return self.request("/api/state")["subtitles"]

    def row(self, sub):
        return next(f for f in self.results()["files"] if f["path"] == str(sub))

    def undo(self, row, expected=200):
        body = {"path": row["path"], "revision": row["revision"]}
        return self.request("/api/subtitles", body, expected=expected)

    def refused(self, row, sub, text):
        self.assertIn(text, self.undo(row, expected=400)["error"])
        if sub.exists():
            self.assertEqual(sub.read_text(), "moved")
        self.assertEqual(self.row(sub)["status"], "fixed")

    def test_empty_states_differ(self):
        self.assertEqual(self.results(), {"on": True, "ok": 0, "files": []})
        (self.state / "subtitles.db").unlink()
        self.assertEqual(self.results(), {"on": True, "ok": 0, "files": []})
        self.mode("off")
        self.assertEqual(self.results(), {"on": False, "ok": 0, "files": []})

    def test_ok_files_are_counted_and_the_others_listed(self):
        self.add("E1", "ok")
        self.add("E2", "ok")
        long = "right lines were in Example.srt, " + "x" * 500
        held, fixed = self.add("E3", "held", long), self.add("E4", "fixed", "+0.90 s")
        found = self.results()
        self.assertEqual(found["ok"], 2)
        rows = {f["path"]: f for f in found["files"]}
        self.assertEqual(set(rows), {str(held), str(fixed)})
        self.assertEqual((rows[str(held)]["status"], rows[str(held)]["detail"]), ("held", long))
        self.assertFalse(rows[str(held)]["undo"])
        self.assertTrue(rows[str(fixed)]["undo"])
        self.assertGreater(rows[str(fixed)]["checked"], 0)

    def test_unreadable_results_do_not_hide_the_rest(self):
        shutil.rmtree(self.library)
        self.assertEqual(self.results()["error"], "ValueError")
        self.library.mkdir()
        (self.state / "subtitles.db").write_text("not a database, only some text")
        self.assertEqual(self.results()["error"], "DatabaseError")

    def test_undo_puts_the_original_back_for_good(self):
        sub, other = self.add("E1", "fixed"), self.add("E2", "fixed")
        row = self.row(sub)
        self.undo(row)
        self.assertEqual((sub.read_text(), other.read_text()), ("first", "moved"))
        self.assertEqual(self.row(sub)["status"], "restored")
        self.assertFalse(self.row(sub)["undo"])
        self.undo(row, expected=400)
        with patch.object(subtitles, "measure", side_effect=AssertionError):
            self.assertEqual(list(subtitles.scan(self.work, [self.season])), [True])
            # A new video starts a new check, which still recognizes the original.
            (self.season / "E1.mkv").write_text("new")
            self.assertEqual(list(subtitles.scan(self.work, [self.season])), [True])
        self.assertEqual((sub.read_text(), self.row(sub)["status"]), ("first", "restored"))

    def test_request_is_guarded_and_never_names_a_file(self):
        sub = self.add("E1", "fixed")
        row = self.row(sub)
        body = {"path": row["path"], "revision": row["revision"]}
        self.request("/api/subtitles", body, headers={}, expected=401)
        self.request("/api/subtitles", body, headers={"Cookie": self.cookie}, expected=403)
        unknown = self.season / "E9.en.srt"
        unknown.write_text("moved")
        for bad in (
            [],
            {},
            {**body, "path": str(unknown)},
            {**body, "path": [row["path"]]},
            {**body, "path": f"{self.season}/../Season 01/{sub.name}"},
            {**body, "revision": "1:1|1:1"},
            {**body, "revision": None},
        ):
            self.request("/api/subtitles", bad, expected=400)
        self.assertEqual((sub.read_text(), unknown.read_text()), ("moved", "moved"))

    def test_changed_or_missing_files_are_refused(self):
        sub = self.add("E1", "fixed")
        row = self.row(sub)
        backup = self.work.backup(sub)
        backup.rename(backup.with_suffix(".away"))
        self.refused(row, sub, "original")
        backup.with_suffix(".away").rename(backup)
        (self.season / "E1.mkv").rename(self.season / "other.mkv")
        self.refused(row, sub, "gone")
        (self.season / "other.mkv").rename(self.season / "E1.mkv")
        sub.write_text("from Bazarr")
        self.assertIn("changed", self.undo(row, expected=400)["error"])
        self.assertEqual(sub.read_text(), "from Bazarr")
        sub.unlink()
        self.refused(row, sub, "gone")
        shutil.rmtree(self.season)
        self.refused(row, sub, "gone")

    def test_only_the_folder_being_checked_is_busy(self):
        sub = self.add("E1", "fixed")
        far = self.add("E1", "fixed", folder=self.library / "Example Show/Season 02")
        rows = self.row(sub), self.row(far)

        def during_the_check(folder):
            self.refused(rows[0], sub, "checking")
            self.undo(rows[1])

        work = SimpleNamespace(state=self.state, folder=during_the_check)
        self.assertEqual(list(subtitles.scan(work, [self.season])), [True])
        self.assertEqual(far.read_text(), "first")
        self.undo(rows[0])
        self.assertEqual(sub.read_text(), "first")

    def test_undo_is_offered_only_where_it_can_work(self):
        sub = self.add("E1", "fixed")
        replaced = self.add("E2", "fixed", downloads=1)
        requested = self.add("E3", "requested", downloads=1)
        outside = self.add("E4", "fixed", folder=self.state.parent / "elsewhere")
        row = self.row(sub)
        self.assertTrue(row["undo"])
        for other in (replaced, requested, outside):
            self.assertFalse(self.row(other)["undo"])
            self.undo(self.row(other), expected=400)
        for mode in ("check", "off"):
            self.mode(mode)
            self.assertFalse(self.row(sub)["undo"])
            self.refused(row, sub, "cannot be undone")
        self.mode("fix")
        with patch("os.statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            found = subtitles.results(subtitle_settings(), self.state)
        self.assertFalse(any(f["undo"] for f in found["files"]))

    def test_a_failed_write_keeps_the_repair(self):
        sub = self.add("E1", "fixed")
        with patch.object(Path, "write_bytes", side_effect=PermissionError):
            self.refused(self.row(sub), sub, "Could not write")
        self.assertEqual(len(list(self.season.iterdir())), 2)
