import base64
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from splicarr.config import settings
from splicarr.web import Server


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
        self.wake = threading.Event()
        self.server = Server(("127.0.0.1", 0), "example-test-only", self.wake, {})
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.headers = {
            "Authorization": "Basic " + base64.b64encode(b"admin:example-test-only").decode(),
            "Content-Type": "application/json",
            "X-Splicarr": "1",
        }
        self.app = {"SONARR_URL": "https://sonarr.example.invalid/base", "SONARR_KEY": "test-only"}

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
        for path in ("/", "/app.css", "/app.js", "/icon.svg", "/api/state"):
            self.request(path, headers={}, expected=401)
            self.assertTrue(self.request(path))
        self.request("/../private/settings.json", expected=404)
        self.request(
            "/api/settings",
            {},
            headers={"Authorization": self.headers["Authorization"]},
            expected=403,
        )
        with self.assertRaises(ValueError):
            Server(("127.0.0.1", 0), "short", self.wake, {})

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
            "status": "review",
            "label": "Example",
            "reason": "multiple cuts",
            "token": "private-id",
            "identity": ["private-id"],
            "items": [{"name": "Film", "playlist": "/downloads/sample", "target": 5}],
        }
        (self.state / "sonarr.preview.json").write_text(json.dumps([job]))
        (self.state / "radarr-demo.json").write_text(json.dumps(dict(job, status="complete")))
        rows = self.request("/api/state")["jobs"]
        self.assertEqual(len(rows), 2)
        self.assertNotIn("private-id", json.dumps(rows))
        self.assertNotIn("target", json.dumps(rows))
        with patch.dict(os.environ, {"DRY_RUN": "false"}):
            self.assertEqual(len(self.request("/api/state")["jobs"]), 1)
