"""Radarr can import a bare stream from the disc before the worker sees the finished download."""

import io
import json
import os
import shutil
import time
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from splicarr import web, worker
from splicarr.__main__ import status
from splicarr.arr import Arr
from tests.test_disc import make_clip, make_dvd, make_iso, make_pl
from tests.test_worker import WorkerCase


def utc(offset=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset))


class RawImportCase(WorkerCase):
    """A Radarr with its library on disk. Its import rules follow Radarr 7.0.3.

    ManualImport deletes the old file and every subtitle tracked for it before it copies the new
    one. When that copy fails, the command still ends as completed.
    """

    def setUp(self):
        super().setUp()
        self.clip = self.bd / "STREAM/00001.m2ts"
        self.library = self.cfg.state.parent / "LIBRARY"
        self.folder = self.library / "Feature (2001)"
        self.folder.mkdir(parents=True)
        self.raw = self.folder / "Feature (2001) BR-DISK.m2ts"
        self.mkv = self.folder / "Feature (2001) Remux-1080p.mkv"
        self.film["path"] = str(self.folder)
        self.tracked = []
        self.copy_fails = False
        self.delete_later = False
        self.ran = 0  # Commands that Radarr has carried out.
        self.forgotten = False
        self.cfg = replace(self.cfg, library=(self.library,))

    def api(self, endpoint, body=None, **params):
        if endpoint == "history/since":
            return [e for e in self.history if e["date"] >= params["date"]]
        if endpoint == "filesystem":
            folder = Path(params["path"])
            files = sorted(folder.iterdir()) if folder.is_dir() else []
            return {"files": [{"name": f.name, "size": f.stat().st_size} for f in files]}
        if endpoint == "extrafile":
            return self.tracked
        if endpoint == "command/3":
            if self.forgotten:  # Radarr drops finished commands after a while.
                raise HTTPError(endpoint, 404, "Not Found", {}, None)
            if self.ran < len(self.posts):
                self.ran = len(self.posts)
                self.replace_file()
            return {"status": "completed"}
        return super().api(endpoint, body, **params)

    def library_file(self, number, path):
        file = {"id": number, "path": str(path), "size": path.stat().st_size}
        self.film.update(hasFile=True, movieFile=file)

    def replace_file(self):
        old = self.film.pop("movieFile", None)
        self.film["hasFile"] = False
        if old:
            Path(old["path"]).unlink()
            if not self.delete_later:
                self.delete_extras()
        if self.copy_fails:
            return
        name = Path(self.posts[-1]["files"][0]["path"]).relative_to("/shared/remux")
        os.link(self.cfg.stage / name, self.mkv)
        self.library_file(41, self.mkv)

    def delete_extras(self):
        for extra in self.tracked:
            (self.folder / extra["relativePath"]).unlink(missing_ok=True)
        self.tracked = []

    def subtitle(self, name, tracked=True):
        path = self.folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("text of " + name)
        if tracked:
            self.tracked.append({"type": "subtitle", "movieFileId": 40, "relativePath": name})
        return path

    def import_raw(self, number=40, **changes):
        """What Radarr does on its own: link the largest stream and record where it came from."""
        self.raw.unlink(missing_ok=True)
        os.link(self.clip, self.raw)
        self.library_file(number, self.raw)
        self.history.append(
            {
                "id": len(self.history) + 1,
                "date": utc(1),
                "eventType": "downloadFolderImported",
                "movieId": 1,
                "downloadId": "sample",
                "data": {
                    "fileId": str(number),
                    "droppedPath": "/incoming/Feature/BDMV/STREAM/00001.m2ts",
                    "importedPath": str(self.raw),
                    "downloadClientName": "example",
                },
                **changes,
            }
        )
        return self.history[-1]

    def jobs(self):
        return [json.loads(p.read_text()) for p in self.cfg.state.glob("radarr-*.json")]

    def shown(self):
        (job,) = web.jobs(self.cfg)
        return job

    def act(self, action, **extra):
        web.act({**self.shown(), "action": action, **extra})
        self.poll()

    def held(self, reason):
        """The release waits in Review with a reason, and nothing was sent or replaced."""
        self.assertEqual(self.job()["status"], "review")
        self.assertIn(reason, self.job()["reason"])
        self.assertFalse(self.posts)

    def replaced(self):
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.job()["items"][0]["done"], "imported")
        self.assertEqual(sorted(f.suffix for f in self.folder.glob("*.m*")), [".mkv"])
        self.assertTrue(self.clip.is_file() and self.pl.is_file())
        self.assertFalse(list(self.cfg.stage.iterdir()))

    def missed(self):
        """The first live poll, then an import that no poll ever sees in the queue."""
        self.poll()
        self.import_raw()
        self.poll()


class DetectionTests(RawImportCase):
    def test_import_between_two_polls(self):
        self.poll()
        self.rows.append(dict(self.row, status="downloading", sizeleft=1))
        self.poll()
        self.assertFalse(self.jobs())
        self.rows.pop()
        self.import_raw()
        self.poll()
        job = self.shown()
        self.assertEqual((job["status"], job["label"]), ("planned", "Feature"))
        self.assertEqual(job["replaces"], str(self.raw))
        self.assertEqual(job["items"][0]["playlist"], str(self.pl))
        self.assertNotIn("sample", json.dumps(job))  # The download ID stays private.
        out = io.StringIO()
        with redirect_stdout(out):
            status(self.cfg.state, review_only=True)
        self.assertIn(str(self.raw), out.getvalue())

    def test_import_during_the_grace_period(self):
        self.cfg = replace(self.cfg, grace_seconds=120)
        self.start()
        self.assertEqual(self.job()["status"], "waiting")
        self.rows.pop()
        self.import_raw()
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")

    def test_import_while_the_queue_still_lists_the_release(self):
        self.cfg = replace(self.cfg, grace_seconds=120)
        self.start()
        self.import_raw()
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")

    def test_nothing_happens_without_an_approval(self):
        self.missed()
        first = self.job()
        self.app = Arr(self.app.endpoint)  # A restart keeps nothing but the state directory.
        self.app.api = Mock(side_effect=self.api)
        for _ in range(3):
            self.poll()
        self.assertEqual(self.job(), first)
        self.assertTrue(self.raw.is_file())
        self.convert.assert_not_called()
        self.assertFalse(self.posts)

    def test_import_while_the_worker_was_down(self):
        self.poll()
        self.import_raw()
        self.history.append({**self.history[0], "id": 2, "date": utc(2), "eventType": "grabbed"})
        self.poll()
        self.assertEqual(len(self.jobs()), 1)
        # Only newer events count from here on.
        next(self.cfg.state.glob("radarr-*.json")).unlink()
        self.poll()
        self.assertFalse(self.jobs())

    def test_crash_before_the_event_is_marked_as_seen(self):
        save = worker.save

        def crash(path, value):
            if path.name == "radarr.history.json":
                raise SystemExit
            save(path, value)

        self.poll()
        self.import_raw()
        with patch.object(worker, "save", side_effect=crash), self.assertRaises(SystemExit):
            self.poll()
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")

    def test_unsaved_progress_does_not_start_the_job_over(self):
        save = worker.save

        def full(path, value):
            if path.name == "radarr.history.json":
                raise OSError
            save(path, value)

        self.poll()
        self.import_raw()
        with patch.object(worker, "save", side_effect=full):
            with self.assertRaises(OSError):
                self.poll()
            web.act({**self.shown(), "action": "approve"})
            with self.assertRaises(OSError):
                self.poll()
        self.replaced()

    def test_dry_run_leaves_the_import_for_live_mode(self):
        self.poll()
        self.import_raw()
        before = sorted(self.cfg.state.iterdir())
        worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())
        self.assertEqual(
            sorted(self.cfg.state.iterdir()),
            sorted([*before, self.cfg.state / "radarr.preview.json"]),
        )
        self.poll()
        self.assertEqual(self.job()["status"], "planned")

    def test_lost_baseline_stops_the_poll(self):
        self.start()
        (self.cfg.state / "radarr.baseline.json").unlink()
        with self.assertRaisesRegex(worker.Review, "missing baseline"):
            self.poll()

    def test_startup_exclusions_stay_excluded(self):
        self.import_raw(date=utc(-60))  # Imported before live mode.
        self.rows.append(dict(self.row, downloadId="old"))  # Finished before live mode.
        self.poll()
        self.import_raw(downloadId="old")
        self.poll()
        self.poll()
        self.assertFalse(self.jobs())

    def test_state_from_an_older_version(self):
        self.poll()
        (self.cfg.state / "radarr.history.json").unlink()
        os.utime(self.cfg.state / "radarr.baseline.json", (time.time() - 3600,) * 2)
        self.import_raw(date=utc(-7200))
        self.poll()
        self.assertFalse(self.jobs())
        self.import_raw(date=utc(-1800))
        self.poll()
        self.assertEqual(self.job()["status"], "planned")

    def test_other_imports_are_ignored(self):
        self.poll()
        event = self.import_raw()
        data = event["data"]
        self.history.clear()
        self.app.endpoint = replace(self.app.endpoint, clients=("example",))
        for n, changes in enumerate(
            (
                {"downloadId": None},
                {"eventType": "movieFileDeleted"},
                {"data": {**data, "fileId": "39"}},
                {"data": {**data, "downloadClientName": "another"}},
                {"data": {**data, "droppedPath": "/incoming/Feature/feature.m2ts"}},
                {"data": {**data, "droppedPath": "/incoming/Feature/feature.mkv"}},
                {"data": {**data, "droppedPath": "/usenet/Feature/BDMV/STREAM/00001.m2ts"}},
                {"data": {**data, "droppedPath": "/usenet/Feature/FEATURE.ISO"}},
                {"data": {}},
            )
        ):
            self.history.append({**event, "id": n, **changes})
        self.poll()
        self.assertFalse(self.jobs())
        self.history.append({**event, "id": 20})
        self.poll()
        self.assertEqual(len(self.jobs()), 1)

    def test_upgrade_before_the_next_poll_needs_no_review(self):
        self.poll()
        self.import_raw()
        self.mkv.write_bytes(b"better release")
        self.library_file(42, self.mkv)
        self.poll()
        self.assertFalse(self.jobs())

    def test_history_outage_does_not_hold_up_the_queue(self):
        self.poll()
        self.rows.append(self.row)

        def outage(endpoint, *args, **kwargs):
            if endpoint == "history/since":
                raise TimeoutError
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = outage
        with self.assertRaises(TimeoutError):
            self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(len(self.posts), 1)

    def test_sonarr_history_is_never_read(self):
        self.app = self.tv
        self.app.api = Mock(side_effect=self.api)
        self.poll()
        self.poll()
        self.assertEqual({c.args[0] for c in self.app.api.call_args_list}, {"queue"})


class ReplacementTests(RawImportCase):
    def test_approval_replaces_only_the_raw_import(self):
        other = self.library / "Other (2002)" / "Other (2002).m2ts"
        other.parent.mkdir()
        other.write_bytes(b"other")
        self.missed()
        self.act("approve")
        self.replaced()
        self.poll()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["importMode"], "copy")
        self.assertEqual(self.posts[0]["files"][0]["downloadId"], "sample")
        self.assertEqual(self.convert.call_args.args[0], self.pl)
        self.assertEqual(self.clip.read_bytes(), bytes(192))
        self.assertEqual(other.read_bytes(), b"other")

    def split(
        self, folder="Feature", names=("FEATURE D1", "FEATURE D2"), lengths=(3100, 2900), queue=()
    ):
        """Two discs with half of the film each. Radarr takes the stream of the first one."""
        shutil.rmtree(self.bd)
        found = []
        for name, seconds in zip(names, lengths, strict=True):
            bd = self.cfg.downloads / folder / name / "BDMV"
            found.append(make_pl(bd, 1, (1, seconds)))
            make_clip(bd, 1)
        self.pl, self.clip = found[0], found[0].parents[1] / "STREAM/00001.m2ts"
        self.poll()
        event = self.import_raw()
        path = Path("/incoming") / self.clip.relative_to(self.cfg.downloads)
        event["data"]["droppedPath"] = str(path)
        self.rows.extend(queue)
        self.poll()
        return found

    def test_raw_import_of_one_half_is_replaced_by_the_whole_film(self):
        halves = self.split()
        self.assertEqual(self.job()["status"], "planned")
        (item,) = self.job()["items"]
        self.assertEqual([p["playlist"] for p in item["parts"]], list(map(str, halves)))
        self.assertFalse(self.posts)
        self.act("approve")
        self.replaced()
        self.assertEqual(self.convert.call_args.args[-1], halves[1:])

    def test_half_whose_other_disc_is_not_part_of_the_release(self):
        for folder, names in (
            ("Feature", ("FEATURE D1", "OTHER D2")),
            ("Feature", ("FEATURE", "FEATURE D2")),
            # Folders right in the downloads path are separate downloads.
            (".", ("FEATURE D1", "FEATURE D2")),
        ):
            with self.subTest(folder=folder, names=names):
                self.split(folder, names)
                self.held("0 distinct cuts")
                (name,) = self.shown()["choices"]["names"]
                self.assertEqual(name, "Feature (2001)")
                self.assertEqual(len(self.shown()["choices"]["playlists"]), 1)
                for name in names:
                    shutil.rmtree(self.cfg.downloads / folder / name)
                for file in self.cfg.state.iterdir():
                    file.unlink()
                self.bd.mkdir(parents=True)
                self.history.clear()

    def test_half_whose_other_disc_is_a_separate_download(self):
        other = dict(self.row, downloadId="2", movieId=2, sizeleft=1, status="downloading")
        self.split(queue=[dict(other, outputPath="/incoming/Feature/FEATURE D2")])
        self.held("0 distinct cuts")

    def test_half_from_a_download_that_the_queue_still_lists(self):
        self.split(queue=[dict(self.row, trackedDownloadState="imported")])
        self.assertEqual(self.job()["status"], "planned")
        self.assertEqual(len(self.job()["items"][0]["parts"]), 2)

    def test_whole_film_next_to_a_bonus_disc_matches_as_before(self):
        with patch.object(worker, "rest_of_release", side_effect=AssertionError):
            film, _ = self.split(lengths=(6000, 1800))
        self.assertEqual(self.job()["status"], "planned")
        self.assertEqual(self.job()["items"][0]["playlist"], str(film))

    def test_playlist_chosen_from_the_other_disc(self):
        _, film = self.split(lengths=(5000, 6000))
        self.held("multiple movie discs")
        self.act("choose", picks={self.shown()["choices"]["names"][0]: str(film)})
        self.replaced()
        self.assertEqual(self.convert.call_args.args[0], film)

    def test_half_next_to_an_incomplete_disc(self):
        with patch.object(worker, "discover", self.incomplete_second_disc(worker.discover)):
            self.split()
        self.held("0 distinct cuts")
        self.assertTrue(self.shown()["choices"])

    def incomplete_second_disc(self, discover):
        def look(root):
            if root.name == "FEATURE D2":
                (root / "BDMV" / "index.bdmv").unlink(missing_ok=True)
            return discover(root)

        return look

    def test_approval_given_in_a_dry_run_waits_for_live_mode(self):
        self.missed()
        web.act({**self.shown(), "action": "approve"})
        worker.poll(self.app, replace(self.cfg, dry_run=True), Mock())
        self.assertEqual(self.shown()["request"], "approve")
        self.assertFalse(self.posts)
        self.poll()
        self.replaced()

    def test_approval_of_a_plan_without_the_raw_import(self):
        self.missed()
        items = [{k: v for k, v in i.items() if k != "replaces"} for i in self.job()["items"]]
        request = {"action": "approve", "items": items, "identity": self.job()["identity"]}
        (self.cfg.state / "requests").mkdir()
        worker.save(self.cfg.state / "requests" / (self.job()["id"] + ".json"), request)
        self.poll()
        self.held("since this decision")
        self.assertTrue(self.raw.is_file())

    def blocked(self):
        """A raw import held for a reason that goes away before the next retry."""
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        library, self.cfg = self.cfg.library, replace(self.cfg, library=())
        self.missed()
        self.held("LIBRARY")
        self.cfg = replace(self.cfg, library=library)

    def test_confirmed_retry_needs_no_approval(self):
        self.blocked()
        self.act("retry", replace=True)
        self.replaced()
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())
        self.assertNotIn("confirmed", self.job())

    def test_unconfirmed_retry_still_needs_an_approval(self):
        self.blocked()
        self.act("retry", replace="yes")
        self.assertEqual(self.shown()["status"], "planned")
        self.assertTrue(self.raw.is_file())
        self.assertFalse(self.posts)

    def test_confirmed_retry_covers_only_the_file_it_named(self):
        self.blocked()
        web.act({**self.shown(), "action": "retry", "replace": True})
        renamed = self.raw.rename(self.folder / "Feature (2001) renamed.m2ts")
        self.library_file(40, renamed)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.assertEqual(self.shown()["replaces"], str(renamed))
        self.assertFalse(self.posts)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")

    def test_confirmed_retry_does_not_guess_a_playlist(self):
        self.blocked()
        make_clip(self.bd, 2)
        other = make_pl(self.bd, 2, (2, 6000))
        self.act("retry", replace=True)
        self.assertEqual(self.shown()["status"], "review")
        self.assertTrue(self.shown()["choices"])
        self.assertTrue(self.raw.is_file())
        self.assertFalse(self.posts)
        # The old confirmation is used up. A plain retry cannot fall back on it.
        other.unlink()
        self.act("retry")
        self.assertEqual(self.shown()["status"], "planned")
        self.assertFalse(self.posts)

    def test_confirmed_retry_survives_a_wait(self):
        self.blocked()
        with patch.object(worker, "check_release", side_effect=worker.Later("not yet")):
            self.act("retry", replace=True)
        self.assertEqual(self.job()["status"], "active")
        self.assertTrue(self.raw.is_file())
        self.poll()
        self.replaced()

    def test_undo_keeps_the_raw_import(self):
        self.missed()
        web.act({**self.shown(), "action": "approve"})
        web.act({**self.shown(), "action": "undo"})
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.assertTrue(self.raw.is_file())

    def test_external_subtitles_move_to_the_new_name(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.subtitle("Feature (2001) BR-DISK.pt-BR.forced.srt", tracked=False)
        self.subtitle("Subs/English.srt")
        self.subtitle("notes.txt", tracked=False)
        self.missed()
        self.act("approve")
        self.replaced()
        for name, source in (
            ("Feature (2001) Remux-1080p.en.srt", "Feature (2001) BR-DISK.en.srt"),
            (
                "Feature (2001) Remux-1080p.pt-BR.forced.srt",
                "Feature (2001) BR-DISK.pt-BR.forced.srt",
            ),
            ("Subs/English.srt", "Subs/English.srt"),
            ("notes.txt", "notes.txt"),
        ):
            self.assertEqual((self.folder / name).read_text(), "text of " + source)
        self.assertFalse((self.cfg.state / "kept" / self.job()["id"]).exists())

    def test_subtitle_deleted_in_the_background_after_the_import(self):
        self.raw = self.folder / "Feature (2001).m2ts"
        self.mkv = self.folder / "Feature (2001).mkv"
        sub = self.subtitle("Feature (2001).en.srt")
        self.delete_later = True
        self.missed()
        self.act("approve")
        self.assertEqual(self.job()["status"], "active")
        self.assertIn("still removing", self.job()["reason"])
        self.delete_extras()
        self.assertFalse(sub.exists())
        self.forgotten = True
        self.poll()
        self.replaced()
        self.assertEqual(sub.read_text(), "text of " + sub.name)
        self.assertEqual(len(self.posts), 1)

    def test_newer_subtitle_is_not_overwritten(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        new = self.subtitle("Feature (2001) Remux-1080p.en.srt", tracked=False)
        self.missed()
        self.act("approve")
        self.replaced()
        self.assertEqual(new.read_text(), "text of " + new.name)
        (warning,) = self.job()["items"][0]["warnings"]
        self.assertTrue(Path(warning.split(" is in ")[1]).is_file())

    def test_subtitles_need_a_writable_library(self):
        sub = self.subtitle("Feature (2001) BR-DISK.en.srt")
        library, self.cfg = self.cfg.library, replace(self.cfg, library=())
        self.missed()
        self.held("LIBRARY")
        self.assertTrue(sub.is_file() and self.raw.is_file())
        self.cfg = replace(self.cfg, library=library)
        self.folder.chmod(0o500)
        self.addCleanup(self.folder.chmod, 0o700)
        if not os.access(self.folder, os.W_OK):  # Root can write anywhere.
            self.act("retry")
            self.held("LIBRARY")
        self.folder.chmod(0o700)
        self.act("retry")
        self.assertEqual(self.shown()["status"], "planned")

    def test_library_mount_is_optional_without_subtitles(self):
        self.cfg = replace(self.cfg, library=())
        self.missed()
        self.act("approve")
        self.replaced()

    def test_subtitle_that_appears_during_the_remux(self):
        def convert(*args):
            self.subtitle("Feature (2001) BR-DISK.en.srt")
            return self.write_video(*args)

        self.convert.side_effect = convert
        self.missed()
        self.act("approve")
        self.replaced()
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_failed_import_can_be_sent_again(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.copy_fails = True
        self.act("approve")
        self.assertIn("did not import the MKV", self.job()["reason"])
        self.assertFalse(list(self.folder.iterdir()))
        self.assertTrue(Path(self.job()["items"][0]["output"]).is_file())
        for _ in range(2):
            self.poll()
        self.assertEqual(len(self.posts), 1)
        self.copy_fails = False
        self.act("retry")
        self.replaced()
        self.assertEqual(len(self.posts), 2)
        self.convert.assert_called_once()
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_failed_import_that_left_the_raw_file(self):
        self.missed()
        with patch.object(self, "replace_file"):
            self.act("approve")
        self.assertIn("unconfirmed", self.job()["reason"])
        self.act("retry")
        self.replaced()
        self.convert.assert_called_once()

    def test_lost_response_does_not_resubmit(self):
        def disconnected(endpoint, *args, **kwargs):
            value = self.api(endpoint, *args, **kwargs)
            if endpoint == "command":
                raise TimeoutError
            return value

        self.missed()
        self.app.api.side_effect = disconnected
        self.act("approve")
        self.poll()
        self.assertEqual(self.job()["status"], "review")
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(self.raw.is_file())

    def test_subtitles_are_restored_after_an_interruption(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        with patch.object(worker.sidecars, "restore", side_effect=PermissionError):
            self.act("approve")
            for _ in range(4):
                self.poll()
        self.assertEqual(self.job()["reason"], "PermissionError")
        self.assertTrue(self.mkv.is_file())
        self.act("retry")
        self.replaced()
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_rejected_remux_leaves_the_raw_import(self):
        self.convert.side_effect = worker.Review("lost chapters")
        self.missed()
        self.act("approve")
        self.held("lost chapters")
        self.assertTrue(self.raw.is_file())

    def image(self, *titles):
        """Radarr also imports an ISO image as it is. This one is a DVD in a release folder."""
        dvd = self.cfg.state.parent / "VIDEO_TS"
        make_dvd(dvd, *titles)
        self.clip = self.bd.parent / "FEATURE.ISO"
        make_iso(self.clip, dvd)
        shutil.rmtree(self.bd)
        self.pl = self.clip
        self.raw = self.folder / "Feature (2001) DVD.iso"
        self.poll()
        event = self.import_raw()
        event["data"]["droppedPath"] = "/incoming/Feature/FEATURE.ISO"
        self.poll()

    def test_approval_replaces_a_raw_image(self):
        self.image([(0, 6000)], [(1, 600)])
        job = self.shown()
        self.assertEqual((job["status"], job["label"]), ("planned", "FEATURE.ISO"))
        self.assertEqual(job["replaces"], str(self.raw))
        self.assertEqual(self.raw.stat().st_size, self.clip.stat().st_size)
        self.act("approve")
        self.replaced()
        title = self.clip / "VIDEO_TS" / "title-01"
        self.assertEqual(self.convert.call_args.args[0], title)
        self.assertEqual(self.posts[0]["files"][0]["downloadId"], "sample")

    def test_raw_image_that_needs_a_choice_or_has_changed(self):
        self.image([(0, 6000)], [(1, 5990)])
        self.held("2 distinct cuts")
        self.assertTrue(self.raw.is_file())
        self.assertEqual(len(self.shown()["choices"]["playlists"]), 2)
        whole = self.clip.read_bytes()
        self.clip.unlink()
        self.clip.write_bytes(whole + bytes(2048))
        self.act("retry")
        self.held("no longer holds the stream")

    def test_automatic_replacement_of_a_raw_image(self):
        self.cfg = replace(self.cfg, replace_raw=True)
        self.image([(0, 6000)], [(1, 600)])
        self.replaced()
        self.assertEqual(self.convert.call_args.args[0], self.clip / "VIDEO_TS" / "title-01")


class AutomaticTests(RawImportCase):
    """REPLACE_RAW answers only the question that Approve asks. Every check still applies."""

    def setUp(self):
        super().setUp()
        self.cfg = replace(self.cfg, replace_raw=True)

    def test_clear_match_needs_no_approval(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.replaced()
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())
        self.poll()
        self.assertEqual(len(self.posts), 1)

    def test_unclear_match_still_needs_a_choice(self):
        make_pl(self.bd, 2, (1, 5999))
        self.missed()
        self.held("distinct cuts")
        self.assertTrue(self.shown()["choices"])
        self.assertTrue(self.raw.is_file())

    def test_library_file_changed_during_the_remux(self):
        def convert(*args):
            self.raw.unlink()
            self.mkv.write_bytes(b"better release")
            self.library_file(42, self.mkv)
            return self.write_video(*args)

        self.convert.side_effect = convert
        self.missed()
        self.held("library file changed")
        self.assertEqual(self.mkv.read_bytes(), b"better release")

    def test_entries_that_wait_for_approval_keep_waiting(self):
        self.cfg = replace(self.cfg, replace_raw=False)
        self.missed()
        self.cfg = replace(self.cfg, replace_raw=True)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.assertFalse(self.posts)
        self.act("approve")
        self.replaced()

    def test_import_during_the_remux_reuses_the_mkv(self):
        def convert(*args):
            self.import_raw()
            return self.write_video(*args)

        self.convert.side_effect = convert
        self.start()
        self.held("appeared during remux")
        self.poll()
        self.replaced()
        self.convert.assert_called_once()


class ChangeTests(RawImportCase):
    def upgrade(self, *_):
        self.raw.unlink()
        self.mkv.write_bytes(b"better release")
        self.library_file(42, self.mkv)

    def test_library_file_changed_before_the_approval(self):
        self.missed()
        self.upgrade()
        self.act("approve")
        self.held("library file changed")
        self.act("retry")
        self.held("library file changed")
        self.assertEqual(self.mkv.read_bytes(), b"better release")
        self.convert.assert_not_called()

    def test_library_file_changed_during_the_remux(self):
        self.missed()
        self.convert.side_effect = lambda *args: self.write_video(*args) or self.upgrade() or []
        self.act("approve")
        self.held("library file changed")
        self.assertEqual(self.mkv.read_bytes(), b"better release")

    def test_library_file_removed_by_the_user(self):
        self.missed()
        self.film.update(hasFile=False, movieFile=None)
        self.act("approve")
        self.held("library file changed")

    def test_second_raw_import_needs_its_own_approval(self):
        self.missed()
        web.act({**self.shown(), "action": "approve"})
        self.import_raw(number=43)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.assertFalse(self.posts)
        self.act("approve")
        self.replaced()

    def test_renamed_raw_import(self):
        self.missed()
        self.raw = self.raw.rename(self.folder / "Renamed.m2ts")
        self.library_file(40, self.raw)
        self.act("approve")
        self.held("library file changed")
        self.act("retry")
        self.assertEqual(self.shown()["replaces"], str(self.raw))
        self.act("approve")
        self.replaced()

    def test_missing_download(self):
        self.poll()
        self.import_raw()
        away = self.cfg.downloads / "away"
        release = self.bd.parent.rename(away)
        self.poll()
        self.held("missing or linked download path")
        self.assertTrue(self.raw.is_file())
        release.rename(self.bd.parent)
        self.act("retry")
        self.assertEqual(self.shown()["status"], "planned")
        self.bd.rename(away)
        self.act("approve")
        self.held("no longer holds the stream")

    def test_stream_that_differs_from_the_library_file(self):
        self.poll()
        self.import_raw()
        self.clip.unlink()
        self.clip.write_bytes(bytes(384))
        self.poll()
        self.held("no longer holds the stream")

    def test_playlist_changed_after_the_plan(self):
        self.missed()
        make_pl(self.bd, 1, (1, 5990))
        self.act("approve")
        self.held("playlist changed")
        self.convert.assert_not_called()

    def matched_to_another_movie(self):
        """Radarr imports the raw stream for movie 2, but the job so far is about movie 1."""
        first = {**self.film}
        self.film.update(id=2, title="Correct")
        films = {"movie/1": first, "movie/2": self.film}
        self.app.api.side_effect = lambda endpoint, *args, **params: (
            films.get(endpoint) or self.api(endpoint, *args, **params)
        )
        self.rows[:] = [{**self.row, "movieId": 2}]
        self.import_raw(movieId=2)
        self.poll()
        return first

    def test_failed_import_for_another_movie(self):
        with patch.object(self, "replace_file"):
            self.start()
        self.matched_to_another_movie()
        self.assertIn("unconfirmed", self.job()["reason"])
        self.act("retry")
        self.assertEqual(self.shown()["items"][0]["name"], "Correct (2001)")
        self.film.update(hasFile=False, movieFile=None)
        self.act("approve")
        self.assertIn("library file changed", self.job()["reason"])
        self.assertEqual(len(self.posts), 1)

    def test_import_that_was_matched_to_another_movie(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        self.assertIn("space", self.job()["reason"])
        first = self.matched_to_another_movie()
        (item,) = self.shown()["items"]
        self.assertEqual((self.shown()["status"], item["name"]), ("planned", "Correct (2001)"))
        # The first movie can also have received a file. That settles only its own part.
        job = self.job()
        job["items"][0]["target"] = 1
        job["items"][0].pop("replaces")
        first.update(hasFile=True, movieFile={"id": 9, "path": "/movies/first.mkv", "size": 5})
        worker.save(self.cfg.state / (job["id"] + ".json"), {**job, "status": "active"})
        self.poll()
        self.assertEqual(self.job()["status"], "planned")
        self.assertEqual([i["target"] for i in self.job()["items"]], [1, 2])

    def test_automatic_replacement_after_a_match_to_another_movie(self):
        self.cfg = replace(self.cfg, reserve=10**20, replace_raw=True)
        self.start()
        self.matched_to_another_movie()
        self.assertIn("space", self.job()["reason"])
        self.assertEqual([i["name"] for i in self.shown()["items"]], ["Correct (2001)"])

    def test_reassigned_title(self):
        self.missed()
        self.film["title"] = "Another"
        self.act("approve")
        self.held("movie changed")

    def test_library_inside_the_download(self):
        self.folder = self.bd.parent
        self.raw = self.folder / "Feature.m2ts"
        self.app.endpoint = replace(self.app.endpoint, downloads=self.cfg.downloads)
        self.poll()
        data = {"droppedPath": str(self.clip), "fileId": "40"}
        self.import_raw(data=data)
        self.poll()
        self.held("part of the download")

    def test_ambiguous_disc_offers_a_choice(self):
        second = make_pl(self.bd, 2, (1, 5999))
        self.missed()
        self.held("distinct cuts")
        job = self.shown()
        self.act("choose", picks={job["choices"]["names"][0]: str(second)})
        self.replaced()
        self.assertEqual(self.convert.call_args.args[0], second)

    def test_playlist_without_the_imported_stream(self):
        make_pl(self.bd, 1, (2, 6000))
        make_clip(self.bd, 2)
        self.missed()
        self.held("not part of the matching playlist")
        self.assertTrue(self.shown()["choices"])


class RunningJobTests(RawImportCase):
    """A raw import can also arrive while a job for the same download is under way."""

    def test_import_during_the_remux_reuses_the_mkv(self):
        def convert(*args):
            self.import_raw()
            return self.write_video(*args)

        self.convert.side_effect = convert
        self.start()
        self.held("appeared during remux")
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.act("approve")
        self.replaced()
        self.convert.assert_called_once()
        self.validate.assert_called_once()

    def test_import_while_the_job_waits_for_space(self):
        self.cfg = replace(self.cfg, reserve=10**20)
        self.start()
        self.assertEqual(self.job()["status"], "active")
        self.import_raw()
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.assertNotIn("reason", self.job())

    def test_choice_for_the_download_does_not_cover_a_replacement(self):
        second = make_pl(self.bd, 2, (1, 5999))
        self.start()
        self.cfg = replace(self.cfg, reserve=10**20)
        self.act("choose", picks={self.shown()["choices"]["names"][0]: str(second)})
        self.assertIn("space", self.job()["reason"])
        self.import_raw()
        self.cfg = replace(self.cfg, reserve=0)
        self.poll()
        self.held("distinct cuts")

    def test_raw_import_that_upgraded_an_older_file(self):
        old = self.folder / "old.mkv"
        old.write_bytes(b"old")
        self.library_file(12, old)
        self.start()
        self.held("existing movie protected")
        old.unlink()
        self.import_raw()
        self.poll()
        self.act("approve")
        self.replaced()

    def test_own_import_is_never_mistaken_for_a_raw_one(self):
        self.start()
        self.replaced()
        event = self.import_raw()
        self.library_file(41, self.mkv)
        self.raw.unlink()
        self.assertEqual(event["data"]["fileId"], "40")
        self.poll()
        self.assertEqual(self.job()["status"], "complete")
        self.assertNotIn("raw", self.job())


class InterferenceTests(RawImportCase):
    """Something else touches the library, the download or the settings at a bad moment."""

    def during(self, name, action, folder=None):
        """Run an action right after a subtitle copy, or a remux."""
        if name == "remux":
            self.convert.side_effect = lambda *args: self.write_video(*args) or action() or []
            return
        copy = worker.sidecars.shutil.copy2

        def copied(*args):
            value = copy(*args)
            action()
            return value

        context = patch.object(worker.sidecars.shutil, "copy2", side_effect=copied)
        context.start()
        self.addCleanup(context.stop)

    def upgrade(self, number=77, data=b"better release"):
        Path(self.film["movieFile"]["path"]).unlink()
        better = self.folder / "better.mkv"
        better.write_bytes(data)
        self.library_file(number, better)
        return better

    def test_upgrade_during_the_subtitle_backup(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.during("backup", self.upgrade)
        self.act("approve")
        self.held("library file changed")
        self.assertTrue((self.folder / "better.mkv").is_file())

    def test_movie_reassigned_during_the_subtitle_backup(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.during("backup", lambda: self.film.update(title="Another"))
        self.act("approve")
        self.held("movie changed")
        self.assertTrue(self.raw.is_file())

    def test_second_clip_lost_during_the_subtitle_backup(self):
        make_pl(self.bd, 1, (1, 3000), (2, 3000))
        make_clip(self.bd, 2)
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.during("backup", (self.bd / "STREAM/00002.m2ts").unlink)
        self.act("approve")
        self.held("missing clip")
        self.assertTrue(self.raw.is_file())

    def test_subtitle_that_appears_during_the_backup(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.during("backup", lambda: self.subtitle("Feature (2001) BR-DISK.pt.srt"))
        self.act("approve")
        self.assertIn("subtitles are changing", self.job()["reason"])
        self.assertFalse(self.posts)
        self.poll()
        self.replaced()
        for language in ("en", "pt"):
            self.assertTrue((self.folder / f"Feature (2001) Remux-1080p.{language}.srt").is_file())

    def test_movie_reassigned_during_the_remux(self):
        self.missed()
        self.during("remux", lambda: self.film.update(title="Another"))
        self.act("approve")
        self.held("movie changed")
        self.assertTrue(self.raw.is_file())

    def test_second_clip_lost_during_the_remux(self):
        make_pl(self.bd, 1, (1, 3000), (2, 3000))
        make_clip(self.bd, 2)
        self.missed()
        self.during("remux", (self.bd / "STREAM/00002.m2ts").unlink)
        self.act("approve")
        self.held("missing clip")
        self.assertTrue(self.raw.is_file())

    def test_download_that_the_queue_now_contradicts(self):
        self.missed()
        for changes in (
            {"status": "downloading", "sizeleft": 9},
            {"movieId": 123},
            {"outputPath": "/incoming/Other"},
        ):
            self.rows[:] = [self.other, {**self.row, **changes}]
            self.act("approve" if self.shown()["status"] == "planned" else "retry")
            self.held("queue")
        self.rows[:] = [self.other, self.row]
        self.act("retry")
        self.replaced()

    def test_client_that_is_no_longer_allowed(self):
        self.missed()
        self.app.endpoint = replace(self.app.endpoint, clients=("other",))
        self.act("approve")
        self.held("client")

    def test_hidden_files_next_to_the_video_are_left_alone(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        other = self.folder / ".Feature (2001) Remux-1080p.en.srt.partial"
        os.link(self.clip, other)
        self.missed()
        self.act("approve")
        self.replaced()
        self.assertEqual(self.clip.read_bytes(), bytes(192))
        self.assertTrue(other.samefile(self.clip))

    def test_tracked_subtitle_the_worker_cannot_see(self):
        self.subtitle("Subs/English.srt")
        self.missed()
        hidden = self.folder / "Subs/English.srt"
        is_file = Path.is_file
        with patch.object(Path, "is_file", lambda p: p != hidden and is_file(p)):
            self.act("approve")
        self.held("LIBRARY")
        hidden.unlink()  # A stale record must not hold the release forever.
        self.act("retry")
        self.replaced()

    def test_every_version_of_a_subtitle_is_kept(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt").write_text("first")
        self.missed()
        self.copy_fails = True
        self.act("approve")
        self.import_raw(number=43)
        self.subtitle("Feature (2001) BR-DISK.en.srt").write_text("second")
        self.tracked[0]["movieFileId"] = 43
        self.copy_fails = False
        self.poll()
        self.assertIn("unconfirmed", self.job()["reason"])
        self.act("retry")
        self.act("approve")
        self.replaced()
        self.assertEqual((self.folder / "Feature (2001) Remux-1080p.en.srt").read_text(), "second")
        (warning,) = self.job()["items"][0]["warnings"]
        self.assertEqual(Path(warning.split(" is in ")[1]).read_text(), "first")

    def test_late_deletion_from_a_failed_attempt(self):
        self.raw = self.folder / "Feature (2001).m2ts"
        self.mkv = self.folder / "Feature (2001).mkv"
        sub = self.subtitle("Feature (2001).en.srt")
        self.delete_later = self.copy_fails = True
        self.missed()
        self.act("approve")
        self.import_raw(number=43)
        self.copy_fails = False
        self.poll()
        self.act("retry")
        self.act("approve")
        self.assertIn("still removing", self.job()["reason"])
        self.delete_extras()  # For the first raw file.
        self.poll()
        self.replaced()
        self.assertEqual(sub.read_text(), "text of " + sub.name)

    def test_other_tracked_extras_are_kept_too(self):
        self.subtitle("Feature (2001) BR-DISK.nfo-orig")
        self.subtitle("Feature (2001) BR-DISK.nfo")
        self.tracked[0]["type"], self.tracked[1]["type"] = "other", "metadata"
        self.missed()
        self.act("approve")
        self.replaced()
        self.assertEqual(
            sorted(f.name for f in self.folder.iterdir()),
            ["Feature (2001) Remux-1080p.mkv", "Feature (2001) Remux-1080p.nfo-orig"],
        )

    def test_read_only_subtitle_does_not_block_a_retry(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt").chmod(0o444)
        self.missed()
        with patch.object(self, "replace_file"):
            self.act("approve")
        self.assertIn("unconfirmed", self.job()["reason"])
        self.act("retry")
        self.replaced()
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_movie_folder_renamed_before_the_restore(self):
        old = self.subtitle("Subs/English.srt")
        self.wait_for_subtitles()
        self.folder = self.library / "Feature (2001) {tmdb-1}"
        self.folder.mkdir()
        self.mkv = self.mkv.rename(self.folder / self.mkv.name)
        self.film["path"] = str(self.folder)
        self.library_file(41, self.mkv)
        self.poll()
        self.replaced()
        self.assertFalse(old.exists())
        self.assertTrue((self.folder / "Subs/English.srt").is_file())
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def wait_for_subtitles(self):
        """Stop after a confirmed import, while Radarr still has to delete the old subtitle."""
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.delete_later = True
        self.missed()
        self.act("approve")
        self.assertIn("still removing", self.job()["reason"])
        self.delete_extras()

    def test_library_unmounted_before_the_restore(self):
        self.wait_for_subtitles()
        away = self.library.rename(self.library.parent / "away")
        self.poll()
        self.assertIn("library mount", self.job()["reason"])
        self.assertFalse(self.library.exists())
        away.rename(self.library)
        self.poll()
        self.replaced()
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_upgrade_before_the_restore_gets_no_old_subtitles(self):
        self.wait_for_subtitles()
        self.upgrade(data=b"newer")  # As large as the MKV.
        self.poll()
        self.replaced()
        self.assertFalse(list(self.folder.glob("*.srt")))
        self.assertIn("kept", self.job()["items"][0]["warnings"][0])
        self.assertTrue(list(self.cfg.state.rglob("*.srt")))

    def test_upgrade_after_a_failed_restore(self):
        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        with patch.object(worker.sidecars, "restore", side_effect=PermissionError):
            self.act("approve")
            for _ in range(4):
                self.poll()
        self.upgrade()
        self.act("retry")
        self.replaced()
        self.assertIn("changed again", self.job()["items"][0]["warnings"][0])

    def test_new_raw_import_before_the_restore(self):
        self.wait_for_subtitles()
        self.delete_later = False
        self.mkv.unlink()
        self.import_raw(number=43)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        self.act("approve")
        self.replaced()
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def crash_after_the_command(self):
        def crash(endpoint, body=None, **params):
            value = self.api(endpoint, body, **params)
            if endpoint == "command" and body:
                raise SystemExit
            return value

        self.subtitle("Feature (2001) BR-DISK.en.srt")
        self.missed()
        self.app.api.side_effect = crash
        with self.assertRaises(SystemExit):
            self.act("approve")
        self.app.api.side_effect = self.api

    def test_crash_after_the_command_was_accepted(self):
        self.crash_after_the_command()
        self.replace_file()
        self.poll()
        self.replaced()
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_import_that_finishes_after_the_release_was_held(self):
        self.crash_after_the_command()
        self.poll()
        self.assertIn("unconfirmed", self.job()["reason"])
        self.replace_file()
        self.act("retry")
        self.replaced()
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.folder / "Feature (2001) Remux-1080p.en.srt").is_file())

    def test_raw_file_renamed_to_another_type(self):
        self.missed()
        self.library_file(40, self.raw.rename(self.mkv))
        self.act("approve")
        self.held("library file changed")
        self.act("retry")
        self.held("library file changed")
        self.assertTrue(self.mkv.is_file())

    def test_movie_that_is_gone_does_not_hide_other_imports(self):
        self.poll()
        event = self.import_raw()
        self.history.insert(0, {**event, "id": 0, "movieId": 99, "downloadId": "gone"})

        def api(endpoint, *args, **params):
            if endpoint == "movie/99":
                raise HTTPError(endpoint, 404, "Not Found", {}, None)
            return self.api(endpoint, *args, **params)

        self.app.api.side_effect = api
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")

    def test_import_before_the_queue_ever_listed_anything(self):
        self.rows.clear()
        with patch("time.time", return_value=1_700_000_000):
            self.poll()
            self.import_raw()
        with patch("time.time", return_value=1_700_000_050):
            self.poll()
        self.assertEqual(self.shown()["status"], "planned")
        # The first queue that lists something still sets what live mode leaves alone.
        self.assertFalse((self.cfg.state / "radarr.baseline.json").exists())
        self.rows.extend([self.other, {**self.row, "downloadId": "old"}])
        self.poll()
        self.poll()
        self.assertEqual(len(self.jobs()), 1)
        self.act("approve")
        self.replaced()

    def test_dry_run_does_not_list_the_release_twice(self):
        self.missed()
        self.rows.append(self.row)
        self.cfg = replace(self.cfg, dry_run=True)
        self.poll()
        self.assertEqual(self.shown()["status"], "planned")
