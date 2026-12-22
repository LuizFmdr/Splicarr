"""Generated cues and a stand-in for LAPSE. The real binary runs when it is installed."""

import json
import os
import random
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from splicarr import subtitles, transcript
from splicarr.__main__ import main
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
        for n, text in enumerate(("right", "late", "alien"), 1):
            self.add(f"E{n}", text)
        answers = {
            b"right": ("ok", None, ""),
            b"late": ("off", b"moved", "by transcript"),
            b"alien": ("wrong", None, ""),
        }
        with patch.object(subtitles, "by_words", lambda v, s, data, *_: answers[data]):
            work = Checker(self.state, fix=True, whisper="tcp://x:1")
            work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "ok", "E2": "fixed", "E3": "unmatched"})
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

    def test_bazarr_is_asked_a_limited_number_of_times(self):
        sub = self.add("E1", "b0")
        (self.season / "E2.mkv").touch()
        self.fits = {("E2", f"b{n}"): answer(0) for n in range(9)}

        class Fake:
            asked = 0
            paused = True

            def source(self, video, path):
                return {"provider": "example", "subtitles_path": path}

            def ready(self, provider):
                return not Fake.paused

            def reject(self, download):
                Fake.asked += 1
                download["subtitles_path"].write_text(f"b{Fake.asked}")

        work = Checker(self.state, fix=True, bazarr=Fake())
        work.folder(self.season)
        self.assertEqual(self.rows(work), {"E1": "waiting"})
        self.assertEqual((sub.read_text(), Fake.asked), ("b0", 0))
        self.assertFalse(work.pending(self.season / "E1.mkv", sub))
        work.db.execute("UPDATE subtitles SET checked = 0")
        Fake.paused = False
        for _ in range(6):
            work.folder(self.season)
            os.utime(sub, (Fake.asked + 1, Fake.asked + 1))
        self.assertEqual(Fake.asked, subtitles.DOWNLOADS)
        self.assertEqual(self.rows(work), {"E1": "held"})
        self.assertEqual(work.backup(sub).read_text(), "b0")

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

    def ask(self, data, spoken="eng", tag="en", others=()):
        spans = [(s, s + 1500) for s, _ in self.heard]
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
        self.assertIn("15 s of speech without a line", detail)

    def test_a_segment_missing_in_the_middle_is_not_squeezed_in(self):
        extra = [f"zz{n} yy{n} xx{n} ww{n}" for n in range(12)]
        late = [s + 48000 for s in self.starts[60:]]
        between = [240000 + 4000 * n for n in range(12)]
        data = self.subtitle(
            self.starts[:60] + between + late, self.lines[:60] + extra + self.lines[60:]
        )
        status, moved, _ = self.ask(data)
        self.assertEqual(status, "off")
        self.check_places(moved, range(120))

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


class BazarrTests(unittest.TestCase):
    def test_a_download_is_found_and_blacklisted(self):
        posts = []
        video, sub = "/tv/Show/S01/E1.mkv", "/tv/Show/S01/E1.en.srt"
        data = {
            "/api/providers": [
                {"name": "example", "status": "Good"},
                {"name": "other", "status": "DownloadLimitExceeded"},
            ],
            "/api/series": [
                {"path": "/tv/Other", "sonarrSeriesId": 1},
                {"path": "/tv/Show", "sonarrSeriesId": 2},
            ],
            "/api/episodes": [{"path": video, "sonarrEpisodeId": 7}],
            "/api/episodes/history": [
                {"subtitles_path": sub, "subs_id": None},
                {
                    "subtitles_path": sub,
                    "subs_id": "99",
                    "provider": "example",
                    "language": {"code2": "en"},
                },
            ],
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply(json.dumps({"data": data[urlsplit(self.path).path]}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                posts.append((self.path.rstrip("?"), self.headers["X-API-KEY"], parse_qs(body)))
                self.reply(b'""')

            def reply(self, body):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        client = Bazarr(f"http://127.0.0.1:{server.server_port}", "key")
        self.assertIsNone(client.source(Path(video), Path("/tv/Show/S01/E1.pt.srt")))
        self.assertTrue(client.ready("example"))
        self.assertFalse(client.ready("other"))
        client.reject(client.source(Path(video), Path(sub)))
        ((path, key, body),) = posts
        self.assertEqual((path, key), ("/api/episodes/blacklist", "key"))
        self.assertEqual((body["subs_id"], body["episodeid"]), (["99"], ["7"]))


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
