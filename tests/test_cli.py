"""Exercise CLI, urllib and preview using only a loopback fixture."""

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from splicarr.__main__ import main
from tests.test_disc import make_clip, make_pl


class CliTests(unittest.TestCase):
    def test_preview_and_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            env = {}
            for name in ("DOWNLOADS", "STAGE", "STATE"):
                (root / name).mkdir()
                env[name] = str(root / name)
            key = root / "key"
            key.write_text("fixture-key")
            bd = root / "DOWNLOADS/Example/BDMV"
            make_pl(bd, 1, (1, 6000))
            make_clip(bd, 1)
            calls = []

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    path = self.path.split("?")[0]
                    calls.append((path, self.headers.get("X-Api-Key")))
                    if path == "/base/api/v3/queue":
                        record = {
                            "downloadId": "fixture",
                            "movieId": 1,
                            "status": "completed",
                            "sizeleft": 0,
                            "title": "Example",
                            "outputPath": "/queue/Example",
                        }
                        value = {"pageSize": 500, "totalRecords": 1, "records": [record]}
                    elif path == "/base/api/v3/movie/1":
                        value = {
                            "id": 1,
                            "runtime": 100,
                            "title": "Example",
                            "year": 2000,
                            "hasFile": False,
                        }
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(value).encode())

                def log_message(self, *args):
                    pass

            with HTTPServer(("127.0.0.1", 0), Handler) as server:
                thread = threading.Thread(
                    target=server.serve_forever, kwargs={"poll_interval": 0.05}
                )
                thread.start()
                env.update(
                    RADARR_URL=f"http://127.0.0.1:{server.server_port}/base/",
                    RADARR_KEY_FILE=str(key),
                    RADARR_DOWNLOADS="/queue",
                )
                old = os.umask(0o027)
                try:

                    def cli(command):
                        out = io.StringIO()
                        with (
                            patch.dict(os.environ, env, clear=True),
                            patch("sys.argv", ["splicarr", command]),
                            redirect_stdout(out),
                        ):
                            self.assertEqual(main(), 0)
                        return out.getvalue()

                    self.assertIn("planned", cli("once"))
                    self.assertIn("Example (2000)", cli("status"))
                    cli("health")
                    make_pl(bd, 2, (2, 6000))
                    cli("once")
                    result = cli("review")
                    self.assertIn("distinct cuts", result)
                    self.assertNotIn("fixture-key", result)
                    self.assertEqual(
                        calls,
                        [
                            ("/base/api/v3/queue", "fixture-key"),
                            ("/base/api/v3/movie/1", "fixture-key"),
                        ]
                        * 2,
                    )
                    self.assertFalse(list((root / "STAGE").iterdir()))
                finally:
                    os.umask(old)
                    server.shutdown()
                    thread.join()
