import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from splicarr import web, worker
from splicarr.__main__ import show
from splicarr.arr import Arr
from splicarr.config import settings
from tests.test_disc import make_clip, make_dvd, make_iso, make_pl


class WorkerCase(unittest.TestCase):
    """One movie disc, a Radarr that knows the movie, and media tools that always succeed."""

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
        # The app always lists something here. An empty queue means it is still starting.
        self.other = {"status": "downloading", "sizeleft": 1, "downloadId": "other"}
        self.rows = [self.other]
        self.history = []
        self.posts = []
        self.commands = []
        self.app.api = Mock(side_effect=self.api)
        self.info = {"tracks": [{"type": "audio", "properties": {"language": "eng"}}]}
        self.validate = Mock()
        self.convert = Mock(side_effect=self.write_video)
        for name, method in [
            ("convert", self.convert),
            ("validate", self.validate),
            ("inspect", Mock(return_value=(192, self.info, 1080))),
        ]:
            ctx = patch.object(worker.media, name, method)
            ctx.start()
            self.addCleanup(ctx.stop)

    def write_video(self, source, output, *args):
        output.write_bytes(b"video")
        return []

    def api(self, endpoint, body=None, **params):
        if endpoint == "queue":
            return {"records": self.rows, "pageSize": 500, "totalRecords": len(self.rows)}
        if endpoint == "history/since":
            return self.history
        if endpoint == "movie/1":
            return self.film
        if endpoint == "language":
            return [{"name": "English", "id": 1}]
        if endpoint == "qualitydefinition":
            return [{"quality": {"name": "Remux-1080p"}}]
        if endpoint == "command" and body is None:
            return self.commands
        if endpoint == "command":
            self.assertTrue(any(item.get("submitting") for item in self.job()["items"]))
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


class WorkerTests(WorkerCase):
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
            ("REPLACE_RAW", "yes"),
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

    def test_web_names_each_step_of_a_running_job(self):
        seen = []

        def look():
            (job,) = web.jobs(self.cfg)
            seen.append((job["status"], job["progress"]))

        def api(endpoint, *args, **kwargs):
            if endpoint == "command/3":
                look()
            return self.api(endpoint, *args, **kwargs)

        def convert(source, output, *args):
            partial = output.with_suffix(".partial")
            partial.write_bytes(b"x" * 48)
            look()
            parts = output.with_suffix(".dvd")
            parts.mkdir()
            (parts / "title.vob").write_bytes(b"x" * 48)
            look()
            shutil.rmtree(parts)
            partial.unlink()
            return self.write_video(source, output)

        def inspect(*args):
            look()
            return 192, self.info, 1080

        self.app.api.side_effect = api
        self.convert.side_effect = convert
        with patch.object(worker.media, "inspect", side_effect=inspect):
            self.start()
        look()
        steps = [("analyzing", None), ("remuxing", 0.25), ("remuxing", 0.5)]
        self.assertEqual(seen, [*steps, ("importing", None), ("complete", None)])

    def test_web_shows_a_delayed_job_as_waiting(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        (job,) = web.jobs(self.cfg)
        self.assertEqual((job["status"], job["reason"]), ("waiting", "low staging space"))

    def test_dvd_is_matched_named_and_imported_as_a_dvd_remux(self):
        shutil.rmtree(self.bd)
        dvd = self.bd.with_name("VIDEO_TS")
        make_dvd(dvd, [(0, 3000), (1, 3000)], [(2, 600)])
        source = {"quality": {"name": "DVD-R"}}
        api = self.app.api.side_effect
        self.app.api.side_effect = lambda endpoint, *args, **params: (
            [source] if endpoint == "qualitydefinition" else api(endpoint, *args, **params)
        )
        with patch.object(worker.media, "inspect", return_value=(6 * 2048, self.info, 480)):
            self.start()
            self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.job()["items"][0]["playlist"], str(dvd / "title-01"))
        file = self.posts[0]["files"][0]
        self.assertTrue(file["path"].endswith("/Feature (2001) - 480p DVD REMUX.mkv"))
        self.assertEqual(file["quality"]["quality"], source["quality"])
        self.tv.api = Mock(return_value=[{"quality": {"name": "DVD"}}])
        body = self.tv.payload({"target": 2, "episode": 1}, "sample", Path("/a/b.mkv"), 576, [])
        self.assertEqual(body["files"][0]["quality"]["quality"], {"name": "DVD"})

    def image(self, *titles):
        """Replace the Blu-ray by an ISO image of a DVD, with the file that ripping tools add."""
        shutil.rmtree(self.bd)
        dvd = self.cfg.downloads.parent / "VIDEO_TS"
        make_dvd(dvd, *titles)
        image = self.bd.with_name("FEATURE.ISO")
        make_iso(image, dvd)
        image.with_name("FEATURE.MDS").write_bytes(b"MEDIA DESCRIPTOR")
        api = self.app.api.side_effect
        self.app.api.side_effect = lambda endpoint, *args, **params: (
            [{"quality": {"name": "DVD-R"}}]
            if endpoint == "qualitydefinition"
            else api(endpoint, *args, **params)
        )
        context = patch.object(worker.media, "inspect", return_value=(6144, self.info, 576))
        context.start()
        self.addCleanup(context.stop)
        return image

    def test_dvd_image_is_matched_and_imported(self):
        image = self.image([(0, 6000)], [(1, 600)])
        for path in ("/incoming/Feature", "/incoming/Feature/FEATURE.ISO"):
            with self.subTest(path=path):
                (item,) = worker.plan(self.app, [dict(self.row, outputPath=path)], self.cfg)
                self.assertEqual(item["playlist"], str(image / "VIDEO_TS" / "title-01"))
        self.start()
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.convert.call_args.args[0], image / "VIDEO_TS" / "title-01")
        self.assertTrue(
            self.posts[0]["files"][0]["path"].endswith("/Feature (2001) - 576p DVD REMUX.mkv")
        )

    def test_retry_imports_an_image_that_an_older_version_held(self):
        self.image([(0, 6000)])
        with patch.object(worker, "plan", side_effect=worker.Review("ISO requires review")):
            self.start()
        self.poll()
        self.assertEqual(self.job()["status"], "review")
        self.assertEqual(self.job()["reason"], "ISO requires review")
        web.act({**next(web.jobs(self.cfg)), "action": "retry"})
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertNotIn("reason", self.job())
        self.assertEqual(len(self.posts), 1)

    def test_title_chosen_from_one_of_two_images(self):
        first = self.image([(0, 6000)])
        second = first.with_name("BONUS.ISO")
        make_dvd(self.cfg.downloads.parent / "VIDEO_TS", [(0, 5900)])
        make_iso(second, self.cfg.downloads.parent / "VIDEO_TS")
        self.start()
        self.assertEqual(self.job()["reason"], "multiple movie discs")
        held = next(web.jobs(self.cfg))
        titles = [str(image / "VIDEO_TS" / "title-01") for image in (first, second)]
        self.assertEqual([p["playlist"] for p in held["choices"]["playlists"]], titles)
        (name,) = held["choices"]["names"]
        web.act({**held, "action": "choose", "picks": {name: titles[1]}})
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(str(self.convert.call_args.args[0]), titles[1])

    def test_linked_or_unreadable_image(self):
        image = self.image([(0, 6000)])
        row = dict(self.row, outputPath="/incoming/Feature/linked.iso")
        image.with_name("linked.iso").symlink_to(image)
        with self.assertRaisesRegex(worker.Review, "linked ISO image"):
            worker.plan(self.app, [row], self.cfg)
        image.with_name("linked.iso").unlink()
        os.mkfifo(image.with_name("linked.iso"))
        with self.assertRaisesRegex(worker.Review, "unreadable"):
            worker.plan(self.app, [row], self.cfg)
        with self.assertRaisesRegex(worker.Review, "special file"):
            worker.plan(self.app, [self.row], self.cfg)

    def test_image_changed_during_remux_never_reaches_import(self):
        image = self.image([(0, 6000)])
        other = self.cfg.downloads.parent / "VIDEO_TS"

        def swap(*args):
            make_dvd(other, [(0, 5990)])
            make_iso(image, other)
            return self.write_video(*args)

        self.convert.side_effect = swap
        self.start()
        self.assertIn("changed during remux", self.job()["reason"])
        self.assertFalse(self.posts)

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

    def split(self, *second):
        """Replace the disc by two that each hold half of the film. Return both playlists."""
        shutil.rmtree(self.bd)
        halves = []
        for n, cuts in ((1, [3100]), (2, second or [2900])):
            folder = self.bd.parent / f"FEATURE D{n}" / "BDMV"
            for ident, seconds in enumerate(cuts, 1):
                halves.append(make_pl(folder, ident, (ident, seconds)))
                make_clip(folder, ident)
        return halves

    def test_film_on_two_discs_is_joined_and_imported_once(self):
        halves = self.split()
        self.start()
        self.assertEqual(self.job()["status"], "complete")
        (item,) = self.job()["items"]
        self.assertEqual([part["playlist"] for part in item["parts"]], list(map(str, halves)))
        self.assertNotIn("playlist", item)
        source, _, _, _, more = self.convert.call_args.args
        self.assertEqual([source, *more], halves)
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(list(self.cfg.stage.iterdir()))
        (shown,) = next(web.jobs(self.cfg))["items"]
        self.assertEqual(shown["parts"], list(map(str, halves)))
        with patch("builtins.print") as output:
            show(self.job())
        self.assertIn(" + ".join(json.dumps(str(p)) for p in halves), output.mock_calls[1].args)

    def test_plan_for_two_discs_can_be_approved_in_a_dry_run(self):
        self.split()
        self.rows.append(self.row)
        dry = replace(self.cfg, dry_run=True)
        worker.poll(self.app, dry, Mock())
        with patch.dict(os.environ, {"DRY_RUN": "true"}):
            web.act({**next(web.jobs(dry)), "action": "approve"})
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_restart_during_a_join(self):
        self.split()
        self.poll()
        self.rows.append(self.row)
        self.convert.side_effect = TimeoutError
        self.poll()
        self.assertEqual(self.job()["status"], "active")
        self.assertEqual(len(self.job()["items"][0]["parts"]), 2)
        self.convert.side_effect = self.write_video
        staged = self.interrupt_after_remux()
        self.assertTrue(staged.exists())
        self.convert.reset_mock()
        self.poll()
        self.convert.assert_not_called()
        self.assertEqual(len(self.validate.call_args.args[-1]), 1)
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_second_disc_changed_during_a_join(self):
        _, second = self.split()

        def change(*args):
            make_pl(second.parents[1], 1, (1, 2890))
            return self.write_video(*args)

        self.convert.side_effect = change
        self.start()
        self.assertFalse(self.posts)
        self.assertIn("playlist changed", self.job()["reason"])

    def test_incomplete_second_disc(self):
        _, second = self.split()
        (second.parents[1] / "STREAM/00001.m2ts").write_bytes(b"part")
        self.start()
        self.convert.assert_not_called()
        self.assertIn("incomplete clip", self.job()["reason"])

    def test_two_cuts_of_a_film_are_held_and_one_can_be_chosen(self):
        first, _ = self.split(6000)
        self.start()
        self.convert.assert_not_called()
        self.assertEqual(self.job()["reason"], "multiple movie discs")
        held = next(web.jobs(self.cfg))
        (name,) = held["choices"]["names"]
        web.act({**held, "action": "choose", "picks": {name: str(first)}})
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.convert.call_args.args[-1], [])

    def test_parts_of_an_unclear_film_can_be_chosen(self):
        first, long, short = self.split(2900, 2890)
        self.start()
        self.assertIn("several combinations", self.job()["reason"])
        held = next(web.jobs(self.cfg))
        (name,) = held["choices"]["names"]
        for wrong in ([], [str(first), str(first)], [str(long), str(short)], [str(first), "/x"]):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                web.act({**held, "action": "choose", "picks": {name: wrong}})
        picks = {name: [str(first), str(short)]}
        web.act({**held, "action": "choose", "picks": picks})
        self.assertEqual(next(web.jobs(self.cfg))["choices"]["picks"], picks)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.convert.call_args.args[0], first)
        self.assertEqual(self.convert.call_args.args[-1], [short])

    def test_dvd_titles_cannot_be_joined_by_choice(self):
        self.split()
        for n in (1, 2):
            shutil.rmtree(self.bd.parent / f"FEATURE D{n}")
            make_dvd(self.bd.parent / f"FEATURE D{n}" / "VIDEO_TS", [(0, 3000)])
        self.start()
        held = next(web.jobs(self.cfg))
        picks = {held["choices"]["names"][0]: [p["playlist"] for p in held["choices"]["playlists"]]}
        with self.assertRaisesRegex(ValueError, "DVD titles cannot be joined"):
            web.act({**held, "action": "choose", "picks": picks})

    def test_low_space(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        self.assertIn("space", self.job()["reason"])
        self.convert.assert_not_called()
        self.cfg = replace(self.cfg, reserve=0)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertNotIn("reason", self.job())

    def test_delays_reach_review_after_a_day(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        with patch("time.time", return_value=10**10):
            self.poll()
        self.assertEqual(self.job()["status"], "review")

    def test_empty_queue_keeps_the_release_and_the_baseline(self):
        """An app that just restarted lists nothing until it has asked its clients."""
        self.rows.clear()
        self.poll()
        self.rows.append(dict(self.row, downloadId="old"))
        self.poll()
        self.poll()
        self.assertFalse(list(self.cfg.state.glob("radarr-*.json")))
        self.cfg = replace(self.cfg, grace_seconds=120)
        self.rows.append(self.row)
        self.poll()
        self.assertEqual(self.job()["status"], "waiting")
        rows = list(self.rows)
        self.rows.clear()
        self.poll()
        self.rows.extend(rows)
        self.cfg = replace(self.cfg, grace_seconds=0)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_outage_after_remux_reuses_the_staged_file(self):
        self.poll()
        self.rows.append(self.row)
        self.interrupt_after_remux()
        self.assertEqual(self.job()["status"], "active")
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.convert.assert_called_once()
        self.assertEqual(len(self.posts), 1)

    def interrupt_after_remux(self):
        def outage(endpoint, *args, **kwargs):
            if endpoint == "language":
                raise TimeoutError
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = outage
        self.poll()
        self.app.api.side_effect = self.api
        return Path(self.job()["items"][0]["output"])

    def test_truncated_stage_never_reaches_import(self):
        self.poll()
        self.rows.append(self.row)
        staged = self.interrupt_after_remux()
        staged.write_bytes(b"")
        self.poll()
        self.assertFalse(self.posts)
        self.assertEqual(self.job()["status"], "review")
        self.assertTrue(staged.exists())

    def test_staged_file_changed_during_validation_never_reaches_import(self):
        self.poll()
        self.rows.append(self.row)
        staged = self.interrupt_after_remux()
        self.validate.side_effect = lambda *args: staged.write_bytes(b"shortened")
        self.poll()
        self.assertFalse(self.posts)
        self.assertIn("changed before import", self.job()["reason"])

    def test_recheck_media_on_reuse_even_when_size_matches(self):
        self.poll()
        self.rows.append(self.row)
        staged = self.interrupt_after_remux()
        self.validate.side_effect = worker.Review("lost chapters")
        self.poll()
        self.validate.assert_called_once_with(self.pl, staged, self.info, unittest.mock.ANY, [])
        self.assertFalse(self.posts)
        self.assertIn("lost chapters", self.job()["reason"])

    def test_linked_stage_is_never_reused(self):
        self.poll()
        self.rows.append(self.row)
        staged = self.interrupt_after_remux()
        other = staged.with_suffix(".other")
        staged.rename(other)
        staged.symlink_to(other)
        self.poll()
        self.assertFalse(self.posts)
        self.assertEqual(self.job()["status"], "review")
        self.assertTrue(staged.is_symlink())
        self.assertEqual(other.read_bytes(), b"video")

    def test_slow_import_is_not_a_failure(self):
        def slow(endpoint, *args, **kwargs):
            if endpoint == "command/3":
                return {"status": "started"}
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = slow
        with patch("time.sleep"):
            self.start()
        self.assertEqual(self.job()["status"], "active")
        self.app.api.side_effect = self.api
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_ordinary_downloads_never_reach_review(self):
        plain = self.cfg.downloads / "Plain"
        plain.mkdir()
        (plain / "film.mkv").symlink_to("/dev/null")
        (self.cfg.downloads / "single.mkv").symlink_to("/dev/null")
        self.poll()
        for n, path in enumerate(("/incoming/Plain", "/incoming/single.mkv", "/usenet/Film")):
            self.rows.append(dict(self.row, outputPath=path, downloadId=str(n)))
        self.poll()
        states = [json.loads(p.read_text()) for p in self.cfg.state.glob("radarr-*.json")]
        self.assertEqual([j["status"] for j in states], ["ignored", "ignored"])
        self.assertEqual(self.app.skipped, 1)

    def request(self, action, **extra):
        folder = self.cfg.state / "requests"
        folder.mkdir(exist_ok=True)
        key = worker.ticket("radarr", "sample")
        worker.save(folder / (key + ".json"), {"action": action, **extra})

    def approve(self):
        """Preview an old completion and approve its plan before the first live poll."""
        self.rows.append(self.row)
        report = worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())
        self.request("approve", items=report[0]["items"], identity=report[0]["identity"])

    def queue_approval(self):
        dry = replace(self.cfg, dry_run=True)
        self.rows.append(self.row)
        worker.poll(self.app, dry, Mock())
        job = next(web.jobs(dry))
        web.act({**job, "action": "approve"})
        return next(web.jobs(dry))

    def test_undo_before_live_poll_keeps_existing_release_excluded(self):
        queued = self.queue_approval()
        web.act({**queued, "action": "undo"})
        self.poll()
        self.assertFalse(self.posts)
        self.assertFalse(list(self.cfg.state.glob("radarr-*.json")))

    def test_crash_after_acceptance_cannot_offer_undo_or_replay(self):
        queued = self.queue_approval()
        with patch.object(Path, "unlink", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.poll()
        self.assertEqual(self.job()["lastRequestId"], queued["requestId"])
        self.assertTrue(list((self.cfg.state / "requests").glob("*.json")))
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            web.act({**queued, "action": "undo"})
        self.poll()
        self.poll()
        self.assertFalse(list((self.cfg.state / "requests").glob("*.json")))
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_approved_plan_runs_despite_the_baseline(self):
        self.approve()
        worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())
        self.assertFalse(self.posts)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(list((self.cfg.state / "requests").iterdir()))

    def test_approval_covers_only_the_plan_that_was_shown(self):
        self.approve()
        self.pl.unlink()
        make_pl(self.bd, 2, (1, 6001))
        self.poll()
        self.assertIn("since approval", self.job()["reason"])
        self.assertTrue(self.job()["items"][0]["playlist"].endswith("00002.mpls"))
        self.assertFalse(self.posts)

    def test_crash_before_review_cannot_activate_a_changed_plan(self):
        self.approve()
        self.pl.unlink()
        make_pl(self.bd, 2, (1, 6001))
        save = worker.save

        def crash_before_review(path, value):
            if isinstance(value, dict) and value.get("status") == "review":
                raise SystemExit
            save(path, value)

        with (
            patch.object(worker, "save", side_effect=crash_before_review),
            self.assertRaises(SystemExit),
        ):
            self.poll()
        self.poll()
        self.assertFalse(self.posts)
        self.convert.assert_not_called()
        self.assertEqual(self.job()["status"], "review")

    def test_approval_does_not_follow_a_change_of_app(self):
        self.approve()
        self.app.url = "https://replacement.invalid/api/v3/"
        self.poll()
        self.assertIn("queue changed", self.job()["reason"])
        self.assertFalse(self.posts)
        self.convert.assert_not_called()

    def test_approval_detects_new_cut_under_same_filename(self):
        self.approve()
        make_pl(self.bd, 1, (2, 6000))
        make_clip(self.bd, 2)
        self.poll()
        self.assertFalse(self.posts)
        self.assertIn("since approval", self.job()["reason"])

    def choose(self, held, number):
        offered = held["choices"]
        path = next(
            p["playlist"] for p in offered["playlists"] if p["playlist"].endswith(f"{number}.mpls")
        )
        items = web.chosen(held, {offered["targets"][0]["name"]: path})
        self.request("choose", items=items, choices=offered, identity=held["identity"])

    def test_chosen_playlist_settles_an_ambiguous_match(self):
        make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.assertEqual(len(self.job()["choices"]["playlists"]), 2)
        self.choose(self.job(), 2)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertTrue(self.convert.call_args.args[0].name.endswith("2.mpls"))
        self.assertNotIn("choices", self.job())

    def test_choice_rejects_reassigned_movie(self):
        make_pl(self.bd, 2, (2, 5999))
        self.start()
        self.choose(self.job(), 1)
        self.row["movieId"] = 2
        self.poll()
        self.assertFalse(self.posts)
        self.convert.assert_not_called()
        self.assertEqual(self.job()["status"], "review")

    def test_dry_run_choice_rejects_changed_release_with_same_target(self):
        make_pl(self.bd, 2, (2, 5999))
        self.rows.append(self.row)
        held = worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())[0]
        self.choose(held, 1)
        self.row["title"] = "Another release"
        self.poll()
        self.assertIn("queue changed", self.job()["reason"])
        self.request("retry")
        self.poll()
        self.assertIn("distinct cuts", self.job()["reason"])
        self.assertFalse(self.posts)
        self.convert.assert_not_called()

    def test_dry_run_choice_rechecks_library_metadata(self):
        make_pl(self.bd, 2, (2, 5999))
        self.rows.append(self.row)
        held = worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())[0]
        self.choose(held, 1)
        self.film["title"] = "Replacement"
        self.poll()
        self.assertFalse(self.posts)
        self.assertEqual(self.job()["status"], "review")

    def test_choice_detects_new_cut_under_same_filename(self):
        make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.choose(self.job(), 1)
        make_pl(self.bd, 1, (2, 6000))
        self.poll()
        self.assertFalse(self.posts)
        self.assertEqual(self.job()["status"], "review")

        self.request("retry")
        self.poll()
        self.assertNotIn("picks", self.job())
        self.assertIn("distinct cuts", self.job()["reason"])
        self.assertFalse(self.posts)

    def test_choice_survives_outage_after_remux(self):
        make_pl(self.bd, 2, (2, 5999))
        self.start()
        self.choose(self.job(), 1)
        self.interrupt_after_remux()
        self.assertNotIn("output", self.job()["picks"][0])
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.convert.assert_called_once()
        self.validate.assert_called_once()
        self.assertEqual(len(self.posts), 1)

    def test_replanning_preserves_untracked_files(self):
        make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.choose(self.job(), 1)
        staged = self.interrupt_after_remux()
        extras = [staged.parent / name for name in ("notes.txt", "unrelated.mkv")]
        for path in extras:
            path.write_text("keep")
        self.validate.side_effect = worker.Review("runtime mismatch")
        self.poll()
        self.assertEqual(self.job()["status"], "review")
        self.choose(self.job(), 2)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual([p.read_text() for p in extras], ["keep", "keep"])
        self.assertFalse(staged.exists())

    def fail_chosen_import(self):
        make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.choose(self.job(), 2)

        def failed(endpoint, *args, **kwargs):
            if endpoint == "command/3":
                return {"status": "failed"}
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = failed
        self.poll()
        self.assertIn("command failed", self.job()["reason"])
        self.app.api.side_effect = self.api

    def test_undo_during_import_check_prevents_retry(self):
        self.fail_chosen_import()
        held = self.job()
        web.act({**next(web.jobs(self.cfg)), "action": "retry"})
        queued = next(web.jobs(self.cfg))

        def cancel_during_check():
            web.act({**queued, "action": "undo"})
            return False

        with patch.object(self.app, "importing", side_effect=cancel_during_check) as check:
            self.poll()
            check.assert_called_once()
        self.poll()
        self.assertEqual(self.job(), held)
        self.assertEqual(len(self.posts), 1)

    def test_updated_choice_survives_an_in_flight_worker_check(self):
        self.fail_chosen_import()
        held = next(web.jobs(self.cfg))
        name = held["choices"]["names"][0]
        old = held["choices"]["picks"][name]
        web.act({**held, "action": "choose", "picks": {name: old}})
        queued = next(web.jobs(self.cfg))

        def change_during_check():
            web.act({**queued, "action": "choose", "picks": {name: str(self.pl)}})
            return False

        with patch.object(self.app, "importing", side_effect=change_during_check):
            self.poll()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(next(web.jobs(self.cfg))["choices"]["picks"][name], str(self.pl))
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.convert.call_args.args[0], self.pl)
        self.assertEqual(len(self.posts), 2)

    def test_retry_chosen_import_reuses_only_the_validated_file(self):
        self.fail_chosen_import()
        self.assertNotIn("command", self.job()["picks"][0])
        self.commands = [{"name": "ManualImport", "status": "running"}]
        self.request("retry")
        self.poll()
        self.assertEqual(len(self.posts), 1)
        self.commands.clear()
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 2)
        self.convert.assert_called_once()
        self.validate.assert_called_once()

    def test_another_choice_discards_the_staged_file(self):
        self.fail_chosen_import()
        self.choose(self.job(), 1)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(
            [c.args[0].name for c in self.convert.call_args_list], ["00002.mpls", "00001.mpls"]
        )

    def test_choice_made_in_a_dry_run_waits_for_live_mode(self):
        make_pl(self.bd, 2, (2, 5999))
        self.rows.append(self.row)
        dry = replace(self.cfg, dry_run=True)
        self.choose(worker.poll(self.app, dry, Mock())[0], 1)
        worker.poll(self.app, dry, Mock())
        self.assertFalse(self.posts)
        self.poll()
        self.assertEqual(self.job()["status"], "complete")

    def test_choice_must_stay_inside_the_download(self):
        other = make_pl(self.cfg.downloads / "Other" / "BDMV", 1, (1, 6000))
        make_pl(self.bd, 2, (2, 5999))
        self.start()
        held = self.job()
        item = {**held["choices"]["targets"][0], "playlist": str(other)}
        self.request("choose", items=[item], choices=held["choices"], identity=held["identity"])
        self.poll()
        self.assertIn("left the download", self.job()["reason"])
        self.convert.assert_not_called()

    def test_episode_choices_cover_the_release_only(self):
        make_pl(self.bd, 2, (2, 5999))
        series = {"title": "Series", "runtime": 100, "seriesType": "standard"}
        catalog = [
            {"id": 10 * s + n, "episodeNumber": n, "seasonNumber": s, "hasFile": n == 3}
            for s in (1, 2)
            for n in (1, 2, 3)
        ]
        for title, episode, names in (
            ("Series.S01E01", 11, ["S01E01"]),
            ("Series.S01", 11, ["S01E01", "S01E02"]),
        ):
            row = dict(self.row, title=title, seriesId=2, seasonNumber=1, episodeId=episode)
            self.tv.api = Mock(side_effect=[series, catalog])
            with self.subTest(title=title), self.assertRaises(worker.Review) as held:
                worker.plan(self.tv, [row], self.cfg)
            targets = held.exception.choices["targets"]
            self.assertEqual([t["name"][-6:] for t in targets], names)

    def test_episode_choice_must_still_match_the_catalog_and_queue(self):
        make_pl(self.bd, 2, (2, 5999))
        row = dict(self.row, title="Series.S01E01", seriesId=2, seasonNumber=1, episodeId=11)
        series = {"title": "Series", "runtime": 100, "seriesType": "standard"}
        episode = {"id": 11, "episodeNumber": 1, "seasonNumber": 1, "hasFile": False}
        self.tv.api = Mock(side_effect=[series, [episode]] * 4)
        with self.assertRaises(worker.Review) as error:
            worker.plan(self.tv, [row], self.cfg)
        held = {"choices": error.exception.choices}
        picks = web.chosen(held, {"Series - S01E01": str(self.pl)})
        self.assertEqual(worker.plan(self.tv, [row], self.cfg, picks), picks)
        with self.assertRaisesRegex(worker.Review, "episode changed"):
            worker.plan(self.tv, [dict(row, episodeId=12)], self.cfg, picks)
        episode["episodeNumber"] = 2
        with self.assertRaisesRegex(worker.Review, "episode changed"):
            worker.plan(self.tv, [row], self.cfg, picks)

    def test_retry_matches_again(self):
        extra = make_pl(self.bd, 2, (2, 5999))
        self.start()
        self.assertEqual(self.job()["status"], "review")
        extra.unlink()
        self.poll()
        self.assertEqual(self.job()["status"], "review")
        self.request("retry")
        self.poll()
        self.assertEqual(self.job()["status"], "complete")

    def test_retry_accepts_a_changed_queue(self):
        def rename(*args):
            self.row["title"] = "Renamed"
            return self.write_video(*args)

        self.convert.side_effect = rename
        self.start()
        self.assertIn("queue changed", self.job()["reason"])
        self.request("retry")
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.convert.assert_called_once()

    def test_retry_resends_only_when_no_import_is_running(self):
        def failed(endpoint, *args, **kwargs):
            if endpoint == "command/3":
                return {"status": "failed"}
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = failed
        self.start()
        self.assertIn("command failed", self.job()["reason"])
        self.app.api.side_effect = self.api
        self.commands = [{"name": "ManualImport", "status": "started"}]
        self.request("retry")
        self.poll()
        self.assertEqual(self.job()["status"], "review")
        self.assertEqual(len(self.posts), 1)
        self.commands = [{"name": "ManualImport", "status": "failed"}]
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 2)
        self.convert.assert_called_once()

    def test_retry_never_replaces_a_library_file(self):
        def race(*args):
            self.imported()
            return self.write_video(*args)

        self.convert.side_effect = race
        self.start()
        self.assertEqual(self.job()["status"], "review")
        self.request("retry")
        self.poll()
        self.assertEqual(self.job()["items"][0]["done"], "already present")
        self.assertFalse(self.posts)
        self.assertFalse(list(self.cfg.stage.iterdir()))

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
