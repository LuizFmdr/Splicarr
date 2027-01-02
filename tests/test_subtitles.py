"""Generated cues and a stand-in for LAPSE. The real binary runs when it is installed."""

import json
import os
import random
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from splicarr import subtitles, transcript
from splicarr.__main__ import main
from splicarr.config import Subtitles
from splicarr.config import subtitles as subtitle_settings
from splicarr.subtitles import Bazarr, Checker, cues, measure, pairs, place_cuts, retime, texts


def srt(times, text="Line"):
    blocks = []
    for n, (start, end) in enumerate(times, 1):
        span = b" --> ".join(map(subtitles.stamp, (start, end)))
        blocks.append(b"%d\r\n%s\r\n%s %d\r\n" % (n, span, text.encode("cp1252"), n))
    return b"\r\n".join(blocks)


def answer(*offsets, verdict="solid", sigma=12, ratio=1):
    return {"verdict": verdict, "offsets": list(offsets), "sigma": sigma, "ratio": ratio}


WRONG = answer(400000, verdict="nothing", sigma=3)


def kept_copy(state, sub):
    return (state / "replaced" / sub.relative_to(sub.anchor)).read_text()


class FakeBazarr:
    """The parts of Bazarr that Splicarr talks to, for one episode or one movie.

    Like the real one, a blacklist request deletes the file first. Its own search takes only
    what is in automatic. The list of a manual search also has the current file until that is
    blacklisted.
    """

    def __init__(self, test, video, sub, movie=False, title="The Title"):
        self.video, self.sub, self.movie, self.title = video, sub, movie, title
        self.jobs, self.offers, self.automatic, self.posts = [], [], [], []
        self.status, self.broken = "Good", {}
        self.ids = {"radarrid": "3"} if movie else {"seriesid": "2", "episodeid": "7"}
        self.history = [self.event(1, "d0")]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                self.answer(url.path.removeprefix("/api/"), parse_qs(url.query), fake.get)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {key: value for key, (value,) in parse_qs(body).items()}
                self.answer(urlsplit(self.path).path.removeprefix("/api/"), form, fake.post)

            def answer(self, endpoint, values, reply):
                code, body = fake.broken.get(endpoint) or (200, None)
                if self.headers["X-API-KEY"] != "key":
                    code = 401
                if code == 200 and body is None:
                    body = json.dumps(reply(endpoint, values)).encode()
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.client = Bazarr(f"http://127.0.0.1:{server.server_port}", "key")

    def event(self, action, subs_id=None):
        return {
            "action": action,
            "subtitles_path": str(self.sub),
            "subs_id": subs_id,
            "provider": subs_id and "example",
            "language": {"code2": "en", "hi": False},
            "blacklisted": False,
        }

    def offer(self, name, release="Show S01", **more):
        self.offers.append(
            {
                "provider": "example",
                "subtitle": name,
                "language": "en",
                "forced": "False",
                "hearing_impaired": "False",
                "original_format": "False",
                "release_info": [release],
                **more,
            }
        )

    def arrive(self, action, name):
        self.sub.write_text(name)
        self.history.insert(0, self.event(action, name))

    def get(self, endpoint, values):
        kind = "movies" if self.movie else "episodes"
        rejected = {entry["subs_id"] for entry in self.history if entry["blacklisted"]}
        found = {
            "system/jobs": self.jobs,
            "providers": [{"name": "example", "status": self.status}],
            "series": [{"path": None}, {"path": str(self.video.parent), "sonarrSeriesId": 2}],
            "episodes": [{"path": str(self.video), "sonarrEpisodeId": 7, "title": self.title}],
            "movies": [{"path": str(self.video), "radarrId": 3}],
            kind + "/history": self.history,
            f"providers/{kind}": [o for o in self.offers if o["subtitle"] not in rejected],
        }
        if self.movie:
            found["series"] = []
        if "/" in endpoint and endpoint != "system/jobs":
            assert all(values[key] == [number] for key, number in self.ids.items())
        return {"data": found[endpoint]}

    def post(self, endpoint, form):
        assert self.ids.items() <= form.items()
        self.posts.append((endpoint, form))
        if endpoint.endswith("/blacklist"):
            assert form["subtitles_path"] == str(self.sub)
            for entry in self.history:
                entry["blacklisted"] |= entry["subs_id"] == form["subs_id"]
            self.sub.unlink()
            self.history.insert(0, self.event(0))
            if self.automatic:
                self.arrive(1, self.automatic.pop(0))
        else:
            if form["hi"] == "True":
                self.sub = self.sub.with_suffix(".hi.srt")
            self.arrive(2, form["subtitle"])


class CutTests(unittest.TestCase):
    def test_retime_keeps_text_encoding_and_order(self):
        data = srt([(1000, 2000), (5000, 6000), (7000, 8000)], "Olé --> caf\xe9")
        self.assertEqual(texts(data)[0], "Olé --> café 1")
        moved = retime(data, [(1500, 2500), (2000, 3000), (1000, 1200)])
        self.assertEqual(cues(moved), [(1500, 2000), (2000, 2000), (2000, 2000)])
        self.assertEqual(
            [x for x in moved.splitlines() if b"Ol" in x],
            [x for x in data.splitlines() if b"Ol" in x],
        )

    def test_backward_jump_moves_to_the_pause(self):
        # Two lines run on without a pause before the 2.4 second gap where the jump belongs.
        speech = [(s, s + 1500) for s in range(0, 20000, 2000)]
        speech += [(s, s + 1500) for s in range(20400, 40000, 2000)]
        times = [
            (s + (2000 if n >= 10 else 0), e + (2000 if n >= 10 else 0))
            for n, (s, e) in enumerate(speech)
        ]
        self.assertEqual(place_cuts(times, speech, [8], [0, -2000]), [10])
        self.assertEqual(place_cuts(times, speech, [10], [0, -2000]), [10])

    def test_forward_jump_stays(self):
        times = [(s, s + 1500) for s in range(0, 40000, 2000)]
        self.assertEqual(place_cuts(times, times, [8], [0, 2000]), [8])


class CheckerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.state = self.root / "state"
        self.season = self.root / "library/Show/Season 01"
        self.state.mkdir()
        self.season.mkdir(parents=True)
        # Which (episode, text) pairs fit. Everything else is another episode's subtitle.
        self.fits = {}
        self.calls = 0
        self.enterContext(patch.object(subtitles, "measure", self.measure))
        self.output = self.enterContext(redirect_stdout(StringIO()))

    def measure(self, video, name, data, state, quick=False):
        self.calls += 1
        report = self.fits.get((video.stem, data.decode().removeprefix("synced ")), WRONG)
        if data.startswith(b"synced ") and report["verdict"] == "solid":
            return answer(0), data
        return report, b"synced " + data if report["verdict"] == "solid" else None

    def add(self, episode, text, tag="en"):
        (self.season / f"{episode}.mkv").touch()
        sub = self.season / f"{episode}.{tag}.srt"
        sub.write_text(text)
        return sub

    def test_a_dead_link_does_not_stop_the_scan(self):
        self.add("E1", "one")
        (self.season / "E2.en.srt").symlink_to(self.root / "gone.srt")
        self.assertEqual(subtitles.folders([self.root / "library"]), [self.season])

    def rows(self, work):
        return {
            Path(name).name.split(".")[0]: status
            for name, status in work.db.execute("SELECT path, status FROM subtitles")
        }

    def test_swapped_season_is_put_right(self):
        one, two, three = (self.add(f"E{n}", text) for n, text in ((1, "b"), (2, "c"), (3, "c")))
        self.fits = {("E2", "b"): answer(900), ("E3", "c"): answer(-400, 1200)}
        check = Checker(self.state, fix=False)
        check.folder(self.season)
        self.assertEqual(self.rows(check), {"E1": "wrong", "E2": "wrong", "E3": "off"})
        self.assertEqual([p.read_text() for p in (one, two, three)], ["b", "c", "c"])

        fix = Checker(self.state, fix=True)
        fix.folder(self.season)
        self.assertEqual(self.rows(fix), {"E1": "unmatched", "E2": "fixed", "E3": "fixed"})
        self.assertEqual([p.read_text() for p in (one, two, three)], ["b", "synced b", "synced c"])
        self.assertEqual(fix.backup(two).read_text(), "c")
        self.assertEqual(
            {p.name for p in self.season.iterdir()},
            {f"E{n}.{x}" for n in (1, 2, 3) for x in ("mkv", "en.srt")},
        )

    def test_only_shifts_over_half_a_second_are_repaired(self):
        near, far = self.add("E1", "a"), self.add("E2", "b")
        self.fits = {("E1", "a"): answer(-450, 500), ("E2", "b"): answer(100, 550)}
        work = Checker(self.state, fix=True)
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "ok", "E2": "fixed"})
        self.assertEqual([near.read_text(), far.read_text()], ["a", "synced b"])

    def test_finished_and_restored_files_are_left_alone(self):
        sub = self.add("E1", "a")
        self.fits = {("E1", "a"): answer(900)}
        work = Checker(self.state, fix=True)
        work.folder(self.season)
        done = self.calls
        work.folder(self.season)
        self.assertEqual(self.calls, done)
        lost = self.add("E2", "a")
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "fixed", "E2": "unmatched"})
        done = self.calls
        work.folder(self.season)
        self.assertEqual(self.calls, done)
        lost.unlink()
        sub.write_text("a")
        os.utime(sub, (1, 1))
        work.folder(self.season)
        self.assertEqual(
            (self.rows(work), sub.read_text()), ({"E1": "restored", "E2": "unmatched"}, "a")
        )

    def test_uncertain_answers_change_nothing(self):
        subs = [self.add("E1", "weak"), self.add("E2", "lost"), self.add("E3", "bad")]
        self.fits = {
            ("E1", "weak"): answer(700, verdict="nothing", sigma=5),
            ("E3", "bad"): answer(5000),
        }
        real = self.measure
        with patch.object(
            subtitles,
            "measure",
            lambda video, name, data, state, quick=False: (
                (answer(900), data) if data == b"synced bad" else real(video, name, data, state)
            ),
        ):
            work = Checker(self.state, fix=True)
            work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "unsure", "E2": "suspect", "E3": "held"})
        self.assertEqual([s.read_text() for s in subs], ["weak", "lost", "bad"])

    def test_whisper_settles_what_speech_cannot(self):
        for n, text in enumerate(("right", "late", "alien", "loose"), 1):
            self.add(f"E{n}", text)
        answers = {
            b"right": ("ok", None, ""),
            b"late": ("off", b"moved", "by transcript"),
            b"alien": ("wrong", None, ""),
            b"loose": ("held", None, "no sure place"),
        }
        with patch.object(subtitles, "by_words", lambda v, s, data, *_: answers[data]):
            work = Checker(self.state, fix=True, whisper="tcp://x:1")
            work.folder(self.season)
        self.assertEqual(
            self.rows(work), {"E1": "ok", "E2": "fixed", "E3": "unmatched", "E4": "held"}
        )
        self.assertEqual(work.row(self.season / "E4.en.srt")[4], "no sure place")
        self.assertEqual((self.season / "E4.en.srt").read_text(), "loose")
        self.assertEqual((self.season / "E2.en.srt").read_text(), "moved")
        self.assertEqual(work.backup(self.season / "E2.en.srt").read_text(), "late")

    def test_lines_are_found_in_files_that_were_already_repaired(self):
        subs = [self.add("E1", "one two"), self.add("E2", "none"), self.add("E3", "x", "pt")]
        offered = []

        def by_words(video, sub, data, state, server, others):
            offered.append((video.stem, sorted(others)))
            text = next((t for _, t in others if b" " in t), data)
            part = text.split()[int(video.stem[1]) - 1]
            return "wrong", part, "right lines were elsewhere"

        def run(fix, *only):
            work = Checker(self.state, fix=fix, whisper="tcp://x:1")
            pending = work.pending
            with (
                patch.object(subtitles, "by_words", by_words),
                patch.object(work, "pending", lambda v, s: v.stem in only and pending(v, s)),
            ):
                work.folder(self.season)
            return self.rows(work)

        self.assertEqual(run(False, "E1", "E2"), {"E1": "wrong", "E2": "wrong"})
        self.assertEqual([s.read_text() for s in subs], ["one two", "none", "x"])
        # E1 loses the lines of E2 when it is repaired. A later run still finds them.
        self.assertEqual(run(True, "E1"), {"E1": "fixed", "E2": "wrong"})
        self.assertEqual(run(True, "E1", "E2"), {"E1": "fixed", "E2": "fixed"})
        self.assertEqual([s.read_text() for s in subs], ["one", "two", "x"])
        self.assertIn(("E1.en.srt", b"one two"), offered[-1][1])
        self.assertNotIn("E3.pt.srt", [name for _, others in offered for name, _ in others])
        self.assertEqual(kept_copy(self.state, subs[0]), "one two")

    def test_other_languages_never_donate(self):
        self.add("E1", "b")
        self.add("E2", "a", "pt")
        self.fits = {("E2", "b"): answer(0), ("E1", "a"): answer(0)}
        work = Checker(self.state, fix=True)
        work.folder(self.season)
        self.assertEqual(self.rows(work)["E1"], "unmatched")

    def bazarr(self, text="d0", **options):
        """E1 has a subtitle from Bazarr. Texts that start with d belong to E2."""
        sub = self.add("E1", text)
        (self.season / "E2.mkv").touch()
        self.fits = {("E2", f"d{n}"): answer(0) for n in range(9)} | {("E1", "good"): answer(0)}
        fake = FakeBazarr(self, self.season / "E1.mkv", sub, **options)
        return fake, sub, Checker(self.state, fix=True, bazarr=fake.client)

    def later(self, work):
        """Let every waiting time pass."""
        work.db.execute("UPDATE subtitles SET checked = 0")
        work.put_back()

    def test_nothing_happens_while_bazarr_works_on_a_file(self):
        fake, sub, work = self.bazarr("late")
        self.fits[("E1", "late")] = answer(900)
        for job in (
            {"status": "pending", "job_name": f"Syncing {sub}"},
            {"status": "running", "job_name": f"Syncing {sub}"},
            {"status": "running", "job_name": "Downloading", "progress_message": f"Syncing {sub}"},
        ):
            fake.jobs = [job]
            work.folder(self.season)
            self.assertEqual((self.calls, self.rows(work)), (0, {}))
        # Finished, failed or never started. There may be no sync in the history at all.
        fake.jobs = [
            {"status": "failed", "job_name": f"Sync failed {sub}"},
            {"status": "running", "job_name": "Syncing /elsewhere/E1.en.srt"},
        ]
        work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "fixed"}, "synced late"))
        self.assertEqual(fake.posts, [])

    def test_a_good_file_from_bazarr_is_not_touched(self):
        fake, sub, work = self.bazarr("good")
        before = sub.stat()
        work.folder(self.season)
        self.assertEqual((self.rows(work), sub.stat()), ({"E1": "ok"}, before))
        self.assertEqual(fake.posts, [])
        self.assertFalse((self.state / "replaced").exists())

    def test_a_file_that_bazarr_takes_during_the_check_is_not_written(self):
        fake, sub, work = self.bazarr("late")
        self.fits |= {("E1", "late"): answer(900), ("E1", "newer"): answer(0)}
        real = self.measure

        def queue_sync():
            fake.jobs = [{"status": "pending", "job_name": f"Syncing {sub}"}]

        for change, text in ((queue_sync, "late"), (lambda: sub.write_text("newer"), "newer")):

            def during(*args, change=change, **options):
                change()
                return real(*args, **options)

            with patch.object(subtitles, "measure", during):
                work.folder(self.season)
            self.assertEqual((sub.read_text(), self.rows(work)), (text, {}))
            fake.jobs = []
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "ok"})

    def test_a_file_replaced_during_a_good_check_is_checked_again(self):
        _, sub, work = self.bazarr("good")
        real = self.measure

        def during(*args, **options):
            sub.write_text("another")
            return real(*args, **options)

        with patch.object(subtitles, "measure", during):
            work.folder(self.season)
        self.assertTrue(work.pending(self.season / "E1.mkv", sub))

    def test_bazarr_is_asked_a_limited_number_of_times(self):
        fake, sub, work = self.bazarr()
        fake.automatic = ["d1", "d2", "d3", "good"]
        for name in ("d0", *fake.automatic):
            fake.offer(name)
        fake.status = "DownloadLimitExceeded"
        work.folder(self.season)
        self.assertEqual((self.rows(work), fake.posts), ({"E1": "waiting"}, []))
        self.assertFalse(work.pending(self.season / "E1.mkv", sub))
        self.later(work)
        fake.status = "Good"
        for _ in range(6):
            work.folder(self.season)
        self.assertEqual(
            [(endpoint, form["subs_id"]) for endpoint, form in fake.posts],
            [("episodes/blacklist", f"d{n}") for n in range(subtitles.DOWNLOADS)],
        )
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "held"}, "d3"))
        self.assertEqual(work.backup(sub).read_text(), "d0")

    def loose(self, movie=False, **shares):
        """Files with the right words. A share of 0.9 is in time, and 0.7 needs a repair first."""

        def by_words(video, sub, data, *_):
            share = shares[data.decode().removeprefix("moved ")]
            if share >= subtitles.SURE:
                return "ok", None, ""
            return "loose", b"moved " + data if share == 0.7 else data, share

        self.enterContext(patch.object(subtitles, "by_words", by_words))
        fake, sub, work = self.bazarr(next(iter(shares)), movie=movie)
        work.whisper = "tcp://x:1"
        fake.history = [fake.event(1, next(iter(shares)))]
        for name in shares:
            fake.offer(name)
        fake.automatic = list(shares)[1:]
        return fake, sub, work

    def test_a_loose_file_is_replaced_until_one_is_in_time(self):
        for movie in (False, True):
            with self.subTest(movie=movie):
                fake, sub, work = self.loose(movie, x0=0.01, x1=0.3, x2=0.9, x3=0.9)
                work.db.execute("DELETE FROM subtitles")
                shutil.rmtree(self.state / "replaced", ignore_errors=True)
                for _ in range(5):
                    work.folder(self.season)
                self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "ok"}, "x2"))
                self.assertEqual(len(fake.posts), 2)
                self.assertEqual(work.db.execute("SELECT count(*) FROM loose").fetchone(), (0,))

    def test_the_closest_loose_file_stays_when_none_is_in_time(self):
        fake, sub, work = self.loose(x0=0.01, x1=0.6, x2=0.2)
        for _ in range(5):
            work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "held"}, "x1"))
        self.assertEqual(len(fake.posts), 2)
        self.assertFalse(work.pending(self.season / "E1.mkv", sub))
        self.assertIn("60% of its lines in time", self.output.getvalue())

    def test_a_repair_stays_when_it_is_closer_than_every_download(self):
        fake, sub, work = self.loose(x0=0.7, x1=0.2)
        for _ in range(4):
            work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "fixed"}, "moved x0"))

    def test_a_loose_file_stays_when_the_next_one_has_other_words(self):
        fake, sub, work = self.loose(x0=0.4)
        fake.offer("d1")
        fake.automatic = ["d1"]
        real = subtitles.by_words
        with patch.object(
            subtitles,
            "by_words",
            lambda v, s, data, *_: ("wrong", None, "") if data == b"d1" else real(v, s, data),
        ):
            for _ in range(4):
                work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "held"}, "x0"))

    def test_a_loose_file_is_only_reported_in_check_mode(self):
        fake, sub, work = self.loose(x0=0.7, x1=0.9)
        work.fix = False
        work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "off"}, "x0"))
        self.assertEqual(fake.posts, [])

    def test_loose_files_of_an_older_video_are_forgotten(self):
        fake, sub, work = self.loose(x0=0.6)
        work.folder(self.season)
        (self.season / "E1.mkv").write_text("upgrade")
        sub.write_text("x0")
        work.folder(self.season)
        self.assertEqual(work.db.execute("SELECT count(*) FROM loose").fetchone(), (1,))

    def test_the_only_subtitle_is_never_deleted(self):
        fake, sub, work = self.bazarr()
        fake.offer("d0")
        fake.offer("d1", forced="True")
        fake.offer("d2", language="pt-BR")
        work.folder(self.season)
        self.assertEqual((self.rows(work), fake.posts), ({"E1": "waiting"}, []))
        self.assertEqual(sub.read_text(), "d0")
        fake.offer("good")
        fake.automatic = ["good"]
        self.later(work)
        work.folder(self.season)
        work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "ok"}, "good"))

    def test_the_original_returns_and_the_title_decides_when_nothing_arrives(self):
        for movie in (False, True):
            with self.subTest(movie=movie):
                fake, sub, work = self.bazarr(movie=movie)
                work.db.execute("DELETE FROM subtitles")
                shutil.rmtree(self.state / "replaced", ignore_errors=True)
                fake.offer("d0")
                if not movie:
                    fake.offer("d1", "Show S01E01 Another One")
                fake.offer("good", "Show.S01E02.The_Title.720p")
                work.folder(self.season)
                self.assertEqual((sub.exists(), self.rows(work)), (False, {"E1": "requested"}))
                work.put_back()
                self.assertFalse(sub.exists())
                # A restart in between loses nothing.
                work = Checker(self.state, fix=True, bazarr=fake.client)
                self.later(work)
                self.assertEqual((sub.read_text(), self.rows(work)), ("d0", {"E1": "requested"}))
                work.folder(self.season)
                self.assertEqual(len(fake.posts), 1)
                self.later(work)
                work.folder(self.season)
                endpoint, form = fake.posts[1]
                self.assertEqual(endpoint, "providers/" + ("movies" if movie else "episodes"))
                self.assertEqual((form["subtitle"], form["hi"]), ("good", "False"))
                work.folder(self.season)
                self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "ok"}, "good"))

    def returned(self):
        """A wrong file that was put back, after which only a file for the deaf is on offer."""
        fake, sub, work = self.bazarr()
        fake.offer("d0")
        fake.offer("good", hearing_impaired="True")
        work.folder(self.season)
        self.assertFalse(sub.exists())
        self.later(work)
        return fake, sub, work

    def test_a_wrong_file_goes_when_its_replacement_has_another_name(self):
        fake, sub, work = self.returned()
        work.put_back()
        self.assertEqual(sub.read_text(), "d0")
        self.later(work)
        work.folder(self.season)
        self.assertEqual(sub.read_text(), "d0")
        # The request is older than the file that it brought.
        work.db.execute("UPDATE subtitles SET checked = checked - 1")
        work.put_back()
        new = sub.with_suffix(".hi.srt")
        self.assertEqual((sub.exists(), new.read_text(), work.row(sub)), (False, "good", None))
        kept = [file.read_text() for file in work.backup(sub).parent.iterdir()]
        self.assertEqual(kept, ["d0"])
        work.folder(self.season)
        self.assertEqual((work.row(new)[1], len(fake.posts)), ("ok", 2))
        # Undo of a later repair must not bring the wrong episode back.
        self.fits |= {("E1", "late"): answer(900)}
        sub.write_text("late")
        work.folder(self.season)
        self.assertEqual((sub.read_text(), work.original(sub)), ("synced late", b"late"))

    def test_only_the_file_that_was_put_back_is_removed(self):
        def older(sub, work):
            os.utime(sub.with_suffix(".hi.srt"), (1000, 1000))

        def edited(sub, work):
            sub.write_text("mine")

        def same_text_by_hand(sub, work):
            os.utime(sub, (1000, 1000))

        def never_deleted(sub, work):
            work.db.execute("UPDATE subtitles SET detail = 'belongs to E2'")

        def other_language(sub, work):
            sub.with_suffix(".hi.srt").rename(sub.with_name("E1.pt.srt"))

        for change in (older, edited, same_text_by_hand, never_deleted, other_language):
            with self.subTest(change.__name__):
                for file in self.season.iterdir():
                    file.unlink()
                shutil.rmtree(self.state / "replaced", ignore_errors=True)
                _, sub, work = self.returned()
                work.db.execute("UPDATE subtitles SET checked = 0")
                work.folder(self.season)
                work.db.execute("UPDATE subtitles SET checked = checked - 1")
                change(sub, work)
                work.put_back()
                self.assertTrue(sub.exists())
                self.assertIsNotNone(work.row(sub))
                work.db.execute("DELETE FROM subtitles")
                work.db.commit()

    def test_the_best_candidate_comes_first(self):
        fake, sub, work = self.bazarr(title="Benson's Pig")
        source = work.bazarr.source(fake.video, sub)
        fake.offer("deaf", score=86, hearing_impaired="True")
        fake.offer("plain", score=86)
        fake.offer("low", score=70)
        names = [row["subtitle"] for row in work.bazarr.candidates(source, "en")]
        self.assertEqual(names, ["plain", "deaf", "low"])
        fake.offer("titled", "Show.S01E02.Bensons.Pig.720p", score=60)
        fake.offer("curly", "Show S01E02 Benson’s Pig", score=50)
        names = [row["subtitle"] for row in work.bazarr.candidates(source, "en")]
        self.assertEqual(names, ["titled", "curly", "plain", "deaf", "low"])

    def test_nothing_is_put_back_next_to_a_replacement_with_another_name(self):
        fake, sub, work = self.bazarr()
        fake.offer("d0")
        fake.offer("d1")
        work.folder(self.season)
        self.add("E1", "good", "en.hi")
        self.later(work)
        self.assertEqual((sub.exists(), self.rows(work)), (False, {}))

    def test_a_refused_request_leaves_the_file(self):
        fake, sub, work = self.bazarr()
        fake.offer("d0")
        fake.offer("d1")
        for endpoint, broken in (
            ("providers/episodes", (500, b'"All providers are throttled"')),
            ("episodes/blacklist", (500, b'"Subtitles file not found"')),
            ("episodes/history", (200, b"<html>")),
            ("series", (200, b'{"data": ["text"]}')),
            ("episodes", (200, b'{"data": [{"path": %s}]}' % json.dumps(str(fake.video)).encode())),
        ):
            with self.subTest(endpoint):
                fake.broken = {endpoint: broken}
                work.folder(self.season)
                self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "waiting"}, "d0"))
                self.assertEqual((work.row(sub)[3], fake.posts), (0, []))
                self.later(work)

    def test_files_that_did_not_come_from_bazarr_are_held(self):
        for action in (4, 6):
            fake, sub, work = self.bazarr()
            work.db.execute("DELETE FROM subtitles")
            fake.history.insert(0, fake.event(action))
            work.folder(self.season)
            self.assertEqual((self.rows(work), fake.posts), ({"E1": "held"}, []))

    def test_an_upgrade_of_a_repaired_file_is_a_new_original(self):
        _, sub, work = self.bazarr("first")
        self.fits |= {("E1", "first"): answer(900), ("E1", "upgrade"): answer(700)}
        work.folder(self.season)
        sub.write_text("upgrade")
        work.folder(self.season)
        self.assertEqual((self.rows(work), sub.read_text()), ({"E1": "fixed"}, "synced upgrade"))
        self.assertEqual(work.original(sub), b"upgrade")
        kept = {file.read_text() for file in work.backup(sub).parent.iterdir()}
        self.assertEqual(kept, {"first", "upgrade"})
        cfg = Subtitles((self.root / "library",), True, "", Path("/keys/bazarr"), "")
        (found,) = subtitles.results(cfg, self.state)["files"]
        subtitles.undo(cfg, self.state, found["path"], found["revision"])
        self.assertEqual((sub.read_text(), self.rows(work)), ("upgrade", {"E1": "restored"}))

    def test_only_new_files_are_checked_when_asked_to(self):
        old, new = self.add("E1", "a"), self.add("E2", "b")
        self.fits = {("E1", "a"): answer(0), ("E2", "b"): answer(0)}
        for file in (old, old.with_name("E1.mkv")):
            os.utime(file, (1000, 1000))
        work = Checker(self.state, fix=True, since=2000)
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E2": "ok"})
        os.utime(old, (3000, 3000))
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "ok", "E2": "ok"})

    def test_a_round_waits_until_bazarr_answers(self):
        fake, sub, _ = self.bazarr()
        for file in self.season.iterdir():
            os.utime(file, (1000, 1000))
        (self.root / "key").write_text("key\n")
        cfg = Subtitles((self.root / "library",), True, fake.client.url[:-5], self.root / "key", "")
        rounds = []

        def sleep(_):
            rounds.append(self.calls)
            fake.broken = {"system/jobs": (404, b"")}  # an old version has no job list
            if len(rounds) == 2:
                raise KeyboardInterrupt

        fake.broken = {"providers": (503, b"")}
        with (
            patch.object(subtitles.time, "sleep", sleep),
            self.assertRaises(KeyboardInterrupt),
        ):
            subtitles.watch(cfg, self.state)
        self.assertEqual(rounds[0], 0)
        self.assertGreater(rounds[1], 0)
        self.assertEqual(sub.read_text(), "d0")
        self.assertIn("subtitle scan failed BazarrUnavailable", self.output.getvalue())

    def test_pairs(self):
        for name in (
            "A.mkv",
            "A - Extended.mkv",
            "A.en.srt",
            "A - Extended.en.hi.srt",
            "A.en.forced.srt",
            "B.en.srt",
            ".A.en.srt",
        ):
            (self.season / name).touch()
        self.assertEqual(
            {s.name: v.name for s, v in pairs(self.season)[1].items()},
            {"A.en.srt": "A.mkv", "A - Extended.en.hi.srt": "A - Extended.mkv"},
        )


class TranscriptTests(unittest.TestCase):
    """A made-up episode: 120 lines of random words, one stretch of speech per line."""

    def setUp(self):
        rng = random.Random(2)
        words = [a + b for a in "bdfgklmnprst" for b in ("ab", "ek", "il", "ot", "un", "ax")]
        self.lines = [" ".join(rng.sample(words, 5)) for _ in range(120)]
        self.starts = [4000 * n + rng.randint(0, 900) for n in range(120)]
        self.heard = [(s, text.split()) for s, text in zip(self.starts, self.lines, strict=True)]
        self.length = 480

    def subtitle(self, starts, lines=None):
        data = srt([(s, s + 1500) for s in starts])
        for n, text in enumerate(lines or self.lines, 1):
            data = data.replace(b"\nLine %d\r" % n, b"\n" + text.encode() + b"\r")
        return data

    def hear(self, server, sound, spans, tag):
        """What is said between two times, forgiving 0.4 seconds at each end."""
        return [
            (a, [w for s, text in self.heard if a - 400 <= s and s + 1500 <= b + 400 for w in text])
            for a, b in spans
        ]

    def ask(self, data, spoken="eng", tag="en", others=(), missed=()):
        """LAPSE finds no speech in the missed lines, although they are said."""
        spans = [(s, s + 1500) for n, (s, _) in enumerate(self.heard) if n not in missed]
        with (
            patch.object(subtitles, "speech_in", return_value=spans),
            patch.object(transcript, "track", return_value=(1, spoken)),
            patch.object(transcript, "listen", return_value=bytes(self.length * transcript.RATE)),
            patch.object(transcript, "hear", self.hear),
        ):
            return subtitles.by_words(
                Path("E1.mkv"), Path(f"E1.{tag}.srt"), data, None, "tcp://x:1", others
            )

    def error(self, data):
        return max(abs(a - b) for (a, _), b in zip(cues(data), self.starts, strict=True))

    def test_right_wrong_and_foreign(self):
        self.assertEqual(self.ask(self.subtitle(self.starts))[0], "ok")
        other = self.subtitle(self.starts, [f"zz{n} yy{n} xx{n} ww{n}" for n in range(120)])
        self.assertEqual(self.ask(other)[0], "wrong")
        # An untagged or foreign soundtrack is no proof that the episode is wrong.
        self.assertEqual(self.ask(other, spoken="und")[0], "unsure")
        self.assertEqual(self.ask(other, spoken="jpn")[0], "unsure")

    def test_several_jumps(self):
        late = [s + 1500 + 9000 * (n // 40) for n, s in enumerate(self.starts)]
        status, moved, _ = self.ask(self.subtitle(late))
        self.assertEqual(status, "off")
        self.assertLessEqual(self.error(moved), 100)

    def test_a_move_that_is_not_heard_better_is_dropped(self):
        late = self.subtitle([s + 1500 for s in self.starts])
        self.assertEqual(self.ask(late)[0], "off")
        with patch.object(transcript, "said_when_shown", side_effect=[0.68, 0.60]):
            self.assertEqual(self.ask(late), ("unsure", None, ""))

    def test_other_frame_rate_with_a_jump(self):
        fast = [round(s * 25 / 24) + 7000 * (n > 60) for n, s in enumerate(self.starts)]
        status, moved, _ = self.ask(self.subtitle(fast))
        self.assertEqual(status, "off")
        self.assertLessEqual(self.error(moved), 100)

    def shown(self, data):
        return dict(zip(texts(data), (start for start, _ in cues(data)), strict=True))

    def check_places(self, data, numbers):
        """These lines and no others are shown, each when it is said."""
        shown = self.shown(data)
        self.assertEqual(set(shown), {self.lines[n] for n in numbers})
        self.assertLessEqual(
            max(abs(shown[self.lines[n]] - self.starts[n]) for n in numbers), 100
        )
        self.assertEqual(cues(data), sorted(cues(data)))

    def test_segments_in_another_order(self):
        # The subtitle has the third part first. The video never shows the fourth.
        order = [*range(80, 110), *range(40), *range(40, 80)]
        extra = [f"zz{n} yy{n} xx{n} ww{n}" for n in range(20)]
        starts = [4000 * n for n in range(140)]
        places = [starts[n] + self.starts[cue] % 4000 for n, cue in enumerate(order)]
        data = self.subtitle(places + starts[110:130], [self.lines[n] for n in order] + extra)
        status, moved, detail = self.ask(data)
        self.assertEqual(status, "off")
        self.check_places(moved, range(110))
        self.assertIn("110 of 130 lines fit", detail)
        self.assertIn("20 lines dropped", detail)
        self.assertIn("15 s of speech without a line", detail)

    def with_a_segment_too_many(self, late=0):
        """The video never shows 12 lines in the middle. The last 50 lines can be late."""
        extra = [f"zz{n} yy{n} xx{n} ww{n}" for n in range(12)]
        between = [240000 + 4000 * n for n in range(12)]
        after = [s + 48000 + late * (n >= 10) for n, s in enumerate(self.starts[60:])]
        return self.subtitle(
            self.starts[:60] + between + after, self.lines[:60] + extra + self.lines[60:]
        )

    def test_a_segment_missing_in_the_middle_is_not_squeezed_in(self):
        status, moved, _ = self.ask(self.with_a_segment_too_many())
        self.assertEqual(status, "off")
        self.check_places(moved, range(120))

    def test_lines_stay_where_no_speech_was_found(self):
        # At the start, in the middle and up to the end, but the segment too many still goes.
        missed = {*range(15), *range(30, 40), *range(90, 120)}
        status, moved, detail = self.ask(self.with_a_segment_too_many(), missed=missed)
        self.assertEqual(status, "off")
        self.check_places(moved, range(120))
        self.assertIn("120 of 132 lines fit", detail)
        self.assertRegex(detail, r"\d+ placed by the lines around them, 12 lines dropped")

    def test_right_words_at_scattered_times_are_loose(self):
        # Timed for another cut: every few lines the error is a different one.
        rng = random.Random(4)
        starts = sorted(s + 20000 + rng.randint(-9000, 9000) for s in self.starts)
        data = self.subtitle(starts)
        status, best, share = self.ask(data)
        self.assertEqual(status, "loose")
        self.assertLess(share, subtitles.SURE)
        self.assertEqual(sorted(texts(best)), sorted(texts(data)))
        # Lines that are heard while they are shown are fine, whatever their starts say.
        with (
            patch.object(transcript, "said_when_shown", return_value=0.8),
            patch.object(subtitles, "by_segments", return_value=(None, False, "")),
        ):
            self.assertEqual(self.ask(data), ("unsure", None, ""))

    def test_nothing_changes_when_too_many_lines_have_no_sure_place(self):
        data = self.with_a_segment_too_many(late=3000)
        data = retime(data, [(a + 5000, b + 5000) for a, b in cues(data)])
        status, best, _ = self.ask(data, missed=range(70, 120))
        self.assertEqual((status, best), ("loose", data))

    def test_lines_that_overlap_their_neighbors_stay(self):
        times = [(3000 * n, 3000 * n + 4000) for n in range(20)]
        placed = {n: (a + 2000, b + 2000) for n, (a, b) in enumerate(times) if n not in (7, 19)}
        added = transcript.fill(times, placed, 62000)
        self.assertEqual(added, {7: (23000, 27000), 19: (59000, 63000)})

    def test_right_lines_are_cut_out_of_another_subtitle(self):
        # Each subtitle covers three cartoons, and this video is the second one of the other.
        wrong = self.subtitle(self.starts, [f"zz{n} yy{n} xx{n} ww{n}" for n in range(120)])
        whole = self.subtitle(self.starts)
        self.heard = [(s - 160000, text) for s, text in self.heard[40:80]]
        self.starts = [s - 160000 for s in self.starts]
        self.length = 160
        status, moved, detail = self.ask(wrong, others=[("E2.en.srt", whole)])
        self.assertEqual(status, "wrong")
        self.check_places(moved, range(40, 80))
        self.assertTrue(detail.startswith("right lines were in E2.en.srt, 40 of 120 lines fit"))
        # The proof is a second listen while the lines are shown. Without it nothing moves.
        with patch.object(transcript, "on_time", return_value=(0.3, 0)):
            self.assertEqual(self.ask(wrong, others=[("E2.en.srt", whole)])[1], None)

    def test_a_repeated_verse_stays_in_its_place(self):
        # The first time it is said, the subtitle words it differently.
        for n in range(8):
            self.heard[30 + n] = (self.starts[30 + n], self.lines[60 + n].split())
            self.heard[60 + n] = (self.starts[60 + n], [])
        times = [(s, s + 1500) for s in self.starts]
        lines = [(s, text.split()) for s, text in zip(self.starts, self.lines, strict=True)]
        lines[30:38] = [(s, text[:2]) for s, text in lines[30:38]]
        for n in range(8):
            lines[30 + n] = (lines[30 + n][0], self.lines[60 + n].split()[::2])
        heard = [(s, s + 1500, text) for s, text in self.heard]
        placed = transcript.arrange(times, lines, heard)
        self.assertEqual(placed, dict(enumerate(times)))

    def test_markup_and_sound_descriptions_are_not_speech(self):
        text = "<i>JOHN: Don't go.</i>\n[door slams] (sighs) ♪"
        self.assertEqual(transcript.said(text), ["dont", "go"])

    def test_wyoming_exchange(self):
        got = []

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                while line := self.rfile.readline():
                    event = json.loads(line)
                    got.append((event["type"], self.rfile.read(event.get("payload_length", 0))))
                    if event["type"] == "audio-stop":
                        body = json.dumps({"text": "Hello there"}).encode()
                        head = {"type": "transcript", "data_length": len(body)}
                        self.wfile.write(json.dumps(head).encode() + b"\n" + body)
                        return

        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"tcp://127.0.0.1:{server.server_address[1]}"
        heard = transcript.hear(url, bytes(64000), [(500, 1500)], "en")
        self.assertEqual(heard, [(500, ["hello", "there"])])
        self.assertEqual(got[2], ("audio-chunk", bytes(32000)))


class CommandTests(unittest.TestCase):
    def test_settings_and_folder_limits(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            for folder in ("state", "library", "elsewhere"):
                (root / folder).mkdir()
            env = {"STATE": str(root / "state"), "LIBRARY": str(root / "library")}
            for mode, folder in (("off", "library"), ("fix", "elsewhere"), ("maybe", "library")):
                with (
                    patch.dict(os.environ, {**env, "SUBTITLES": mode}),
                    patch("sys.argv", ["splicarr", "subtitles", str(root / folder)]),
                    self.assertRaises(ValueError),
                ):
                    main()
            env["SUBTITLES"] = "check"
            with patch.dict(os.environ, {**env, "SUBTITLES_SINCE": "2026-12-31"}):
                since = subtitle_settings().since
            self.assertEqual(time.strftime("%F %T", time.localtime(since)), "2026-12-31 00:00:00")
            with patch.dict(os.environ, env):
                self.assertEqual(subtitle_settings().since, 0)
            with (
                patch.dict(os.environ, {**env, "SUBTITLES_SINCE": "yesterday"}),
                self.assertRaisesRegex(ValueError, "SUBTITLES_SINCE"),
            ):
                subtitle_settings()


@unittest.skipUnless(shutil.which("lapse") and shutil.which("ffmpeg"), "needs LAPSE")
class LapseTests(unittest.TestCase):
    """The real binary against generated speech."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def ffmpeg(self, *args):
        subprocess.run(["ffmpeg", "-v", "error", *map(str, args)], check=True)

    def test_a_late_second_half_is_repaired(self):
        words = ("quick", "brown", "fox", "jumps", "over", "lazy", "dog", "near", "old", "river")
        rng = random.Random(1)
        times, inputs, clock = [], [], 3000
        for n in range(120):
            text = " ".join(rng.sample(words, rng.randint(3, 9)))
            inputs.append(f"flite=text='{text}',adelay={rng.randint(300, 2600)}[a{n}]")
        for n, graph in enumerate(inputs):
            pause = int(graph.split("adelay=")[1].split("[")[0])
            piece = self.root / f"{n:03}.wav"
            self.ffmpeg("-filter_complex", graph.replace(f"[a{n}]", ""), "-ar", 16000, piece)
            size = (piece.stat().st_size - 78) // 32
            times.append((clock + pause, clock + size))
            clock += size
        names = "".join(f"file '{n:03}.wav'\n" for n in range(len(inputs)))
        (self.root / "list").write_text(names)
        video = self.root / "a.mkv"
        self.ffmpeg("-f", "concat", "-i", self.root / "list", "-af", "adelay=3000", video)
        late = srt([(s + by, e + by) for (s, e), by in zip(times, [500] * 70 + [3000] * 50)])
        report, moved = measure(video, "a.en.srt", late, self.root)
        self.assertEqual((report["verdict"], report["parts"]), ("solid", 2))
        errors = [a[0] - b[0] for a, b in zip(cues(moved), times, strict=True)]
        self.assertLess(max(map(abs, errors)), 300)

    def test_no_speech_is_reported(self):
        self.ffmpeg("-f", "lavfi", "-i", "sine=d=60", self.root / "a.mkv")
        data = srt([(s, s + 1500) for s in range(1000, 50000, 2500)])
        with self.assertRaisesRegex(subtitles.Unreadable, "No speech"):
            measure(self.root / "a.mkv", "a.en.srt", data, self.root)


if __name__ == "__main__":
    unittest.main()
