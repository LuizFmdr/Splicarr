import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from splicarr.__main__ import main
from splicarr.arr import Arr
from splicarr.config import settings
from splicarr.web import Server
from splicarr.worker import ticket


class InterfaceTests(unittest.TestCase):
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
        ctx = patch.object(Arr, "queue", lambda app: self.queue)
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
            ("Show S01 NTSC DVD9 MPEG-2", "DVD", "dvd", None),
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
