import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from splicarr import worker
from splicarr.arr import Arr
from splicarr.config import settings
from tests.test_disc import make_clip, make_pl


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        env = {}
        for name in ("DOWNLOADS", "STATE", "STAGE"):
            (root / name).mkdir()
            env[name] = str(root / name)
        key = root / "key"
        key.write_text("fixture")
        for app in ("SONARR", "RADARR"):
            env.update(
                {
                    app + "_URL": "https://example.invalid/" + app.lower(),
                    app + "_KEY_FILE": str(key),
                    app + "_DOWNLOADS": "/incoming",
                    app + "_STAGE": "/shared/remux",
                }
            )
        context = patch.dict(os.environ, env, clear=True)
        context.start()
        self.addCleanup(context.stop)
        self.cfg = replace(settings(), dry_run=False, grace_seconds=0, reserve=0)
        self.tv, self.app = map(Arr, self.cfg.apps)
        self.bd = self.cfg.downloads / "Feature" / "BDMV"
        self.pl = make_pl(self.bd, 1, (1, 6000))
        make_clip(self.bd, 1)
        self.row = {
            "status": "completed",
            "sizeleft": 0,
            "title": "Feature",
            "movieId": 1,
            "outputPath": "/incoming/Feature",
            "downloadClient": "example",
            "downloadId": "sample",
        }
        self.film = {"id": 1, "hasFile": False, "title": "Feature", "runtime": 100, "year": 2001}
        self.rows = []
        self.posts = []
        self.app.api = Mock(side_effect=self.api)
        self.convert = Mock(side_effect=self.write_video)
        for name, method in [
            ("convert", self.convert),
            ("inspect", Mock(return_value=(192, {}, 1080))),
        ]:
            ctx = patch.object(worker.media, name, method)
            ctx.start()
            self.addCleanup(ctx.stop)

    def write_video(self, source, output, *args):
        output.write_bytes(b"video")
        return ["eng"]

    def api(self, endpoint, body=None, **params):
        if endpoint == "queue":
            return {"records": self.rows, "pageSize": 500, "totalRecords": len(self.rows)}
        if endpoint == "movie/1":
            return self.film
        if endpoint == "language":
            return [{"name": "English", "id": 1}]
        if endpoint == "qualitydefinition":
            return [{"quality": {"name": "Remux-1080p"}}]
        if endpoint == "command":
            self.assertTrue(self.job()["items"][0]["submitting"])
            self.posts.append(body)
            return {"id": 3}
        if endpoint == "command/3":
            self.imported()
            return {"status": "completed"}
        self.fail(endpoint)

    def imported(self):
        self.film.update(hasFile=True, movieFile={"id": 41, "path": "/films/title.mkv", "size": 5})

    def job(self):
        return json.loads(next(self.cfg.state.glob("radarr-*.json")).read_text())

    def poll(self):
        worker.poll(self.app, self.cfg, Mock())

    def start(self):
        self.poll()
        self.rows.append(self.row)
        self.poll()

    def test_default_preview_includes_existing_queue_without_consuming_it(self):
        self.rows.append(self.row)
        cfg = settings()
        self.assertTrue(cfg.dry_run)
        report = worker.poll(self.app, cfg, Mock())
        self.assertEqual(report[0]["status"], "planned")
        self.assertEqual(list(cfg.state.iterdir()), [cfg.state / "radarr.preview.json"])
        self.assertFalse(list(cfg.stage.iterdir()))
        self.convert.assert_not_called()
        self.assertFalse(self.posts)
        self.poll()
        self.poll()
        self.assertFalse(list(cfg.state.glob("radarr-*.json")))
        self.assertFalse(self.posts)

    def test_invalid_configuration(self):
        for key, value in (
            ("DRY_RUN", "no"),
            ("RADARR_URL", "https://user@example.invalid"),
            ("STATE", str(self.cfg.downloads)),
            ("GRACE_SECONDS", "-1"),
        ):
            with (
                self.subTest(key=key),
                patch.dict(os.environ, {key: value}),
                self.assertRaises(ValueError),
            ):
                settings()

    def test_client_filter_and_pagination(self):
        app = Arr(replace(self.app.endpoint, clients=("example",)))
        app.api = Mock(
            side_effect=[
                {"records": [self.row], "pageSize": 1, "totalRecords": 2},
                {
                    "records": [dict(self.row, downloadClient="another", downloadId="other")],
                    "pageSize": 1,
                    "totalRecords": 2,
                },
            ]
        )
        self.assertEqual(app.queue(), {"sample": [self.row]})

    def test_grace_and_native_import(self):
        self.cfg = replace(self.cfg, grace_seconds=120)
        self.start()
        self.assertEqual(self.job()["status"], "waiting")
        self.row["trackedDownloadState"] = "importing"
        with patch("time.time", return_value=10**10):
            self.poll()
            self.convert.assert_not_called()
            self.row.pop("trackedDownloadState")
            self.poll()
        self.assertEqual(self.job()["status"], "complete")

    def test_import_once_and_clean_only_staged_output(self):
        self.start()
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)
        body = self.posts[0]
        self.assertEqual(body["importMode"], "copy")
        self.assertEqual(body["files"][0]["movieId"], 1)
        self.assertTrue(body["files"][0]["path"].startswith("/shared/remux/"))
        self.assertTrue(self.pl.is_file())
        self.assertFalse(list(self.cfg.stage.iterdir()))

    def test_ambiguous_and_existing(self):
        make_pl(self.bd, 2, (2, 5999))
        self.start()
        self.assertIn("distinct cuts", self.job()["reason"])
        self.poll()
        self.convert.assert_not_called()
        self.assertFalse(self.posts)

    def test_existing_movie(self):
        self.imported()
        self.start()
        self.assertEqual(self.job()["status"], "review")
        self.convert.assert_not_called()

    def test_race_with_other_import(self):
        def race(*args):
            self.imported()
            return self.write_video(*args)

        self.convert.side_effect = race
        self.start()
        self.assertFalse(self.posts)
        self.assertEqual(self.job()["status"], "review")
        self.assertTrue(list(self.cfg.stage.rglob("*.mkv")))

    def test_lost_response_does_not_resubmit(self):
        def disconnected(endpoint, *args, **kwargs):
            value = self.api(endpoint, *args, **kwargs)
            if endpoint == "command":
                raise TimeoutError
            return value

        self.app.api.side_effect = disconnected
        self.start()
        self.assertEqual(self.job()["status"], "active")
        self.poll()
        self.poll()
        self.assertEqual(len(self.posts), 1)
        self.assertIn("unconfirmed", self.job()["reason"])
        self.assertTrue(list(self.cfg.stage.rglob("*.mkv")))

    def test_resume_submitted_after_queue_removal(self):
        def disconnected(endpoint, *args, **kwargs):
            if endpoint == "command/3":
                raise TimeoutError
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = disconnected
        self.start()
        self.rows.clear()
        self.app.api.side_effect = self.api
        self.poll()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.job()["status"], "complete")

    def test_low_space(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        self.assertIn("space", self.job()["reason"])
        self.convert.assert_not_called()

    def test_sonarr_season_and_payload(self):
        make_pl(self.bd, 1, (1, 1400))
        make_pl(self.bd, 2, (2, 1400))
        make_pl(self.bd, 3, (2, 1400), (1, 1400))
        make_clip(self.bd, 2)
        rows = [dict(self.row, seriesId=2, seasonNumber=1)]
        episodes = [
            {"id": n, "episodeNumber": n, "seasonNumber": 1, "hasFile": n == 2} for n in (1, 2)
        ]
        series = {"title": "Series", "runtime": 24, "seriesType": "standard"}
        quality = {"name": "Bluray-1080p Remux"}
        self.tv.api = Mock(side_effect=[series, episodes, [{"quality": quality}]])
        items = worker.plan(self.tv, rows, self.cfg)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["playlist"].endswith("00002.mpls"))
        body = self.tv.payload(items[0], "sample", Path("/stage/show.mkv"), 1080, [])
        self.assertEqual(body["files"][0]["episodeIds"], [1])
        self.assertEqual(body["files"][0]["seriesId"], 2)

    def test_single_episode_requires_matching_label(self):
        episode = {"id": 4, "episodeNumber": 3, "seasonNumber": 1, "hasFile": False}
        row = dict(self.row, title="Series.S01E03", seriesId=2, seasonNumber=1, episodeId=4)
        series = {"title": "Series", "runtime": 100, "seriesType": "standard"}
        self.tv.api = Mock(side_effect=[series, [episode]] * 2)
        self.assertEqual(worker.plan(self.tv, [row], self.cfg)[0]["episode"], 4)
        row["title"] = "Series.S01E02"
        with self.assertRaises(worker.Review):
            worker.plan(self.tv, [row], self.cfg)

    def test_sonarr_two_copy_imports_skip_first_after_restart(self):
        self.app = self.tv
        self.row.update(seriesId=2, seasonNumber=1)
        make_pl(self.bd, 1, (1, 1400))
        make_pl(self.bd, 2, (2, 1400))
        make_pl(self.bd, 3, (2, 1400), (1, 1400))
        make_clip(self.bd, 2)
        catalog = [
            {"id": i, "seriesId": 2, "episodeNumber": i, "seasonNumber": 1, "hasFile": False}
            for i in (1, 2)
        ]
        interrupted = True

        def api(endpoint, body=None, **params):
            nonlocal interrupted
            if endpoint == "series/2":
                return {"title": "Series", "runtime": 24, "seriesType": "standard"}
            if endpoint == "episode":
                return catalog
            if endpoint.startswith("episode/"):
                return catalog[int(endpoint.split("/")[1]) - 1]
            if endpoint == "qualitydefinition":
                return [{"quality": {"name": "Bluray-1080p Remux"}}]
            if endpoint == "command":
                self.posts.append(body)
                return {"id": len(self.posts)}
            if endpoint.startswith("command/"):
                n = int(endpoint.split("/")[1])
                catalog[n - 1].update(hasFile=True, episodeFileId=n)
                if interrupted:
                    interrupted = False
                    raise TimeoutError
                return {"status": "completed"}
            if endpoint.startswith("episodefile/"):
                return {"id": int(endpoint.split("/")[1]), "size": 5, "path": "/series/episode.mkv"}
            return self.api(endpoint, body, **params)

        self.app.api = Mock(side_effect=api)
        self.start()
        self.assertEqual(len(self.posts), 1)
        self.poll()
        self.poll()
        self.assertEqual([b["files"][0]["episodeIds"] for b in self.posts], [[1], [2]])
        self.assertEqual([b["importMode"] for b in self.posts], ["copy", "copy"])
        self.assertFalse(list(self.cfg.stage.iterdir()))

    def test_changed_queue_during_remux(self):
        def change(*args):
            self.row["movieId"] = 2
            return self.write_video(*args)

        self.convert.side_effect = change
        self.start()
        self.assertFalse(self.posts)
        self.assertIn("queue changed", self.job()["reason"])
        self.assertTrue(Path(self.job()["items"][0]["output"]).is_file())

    def test_no_cleanup_on_wrong_size(self):
        def wrong_record():
            self.film.update(
                hasFile=True, movieFile={"id": 41, "path": "/films/title.mkv", "size": 3}
            )

        self.imported = wrong_record
        self.start()
        self.assertIn("unconfirmed", self.job()["reason"])
        self.assertTrue(Path(self.job()["items"][0]["output"]).is_file())
