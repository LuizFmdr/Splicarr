"""No media fixtures on disk. The integration case generates its own transport stream."""

import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from splicarr import media
from splicarr.disc import Review
from tests.test_disc import make_pl


def track(n, kind, codec, language="eng", **kwargs):
    return {"id": n, "type": kind, "codec": codec, "properties": dict(language=language, **kwargs)}


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.pl = make_pl(self.root / "BDMV", 1, (1, 120))
        self.out = self.root / "output.mkv"
        self.tracks = [
            track(0, "video", "AVC", pixel_dimensions="1920x1080"),
            track(1, "audio", "TrueHD", audio_channels=8),
            track(2, "audio", "AC-3", "fra", audio_channels=6),
            track(3, "subtitles", "PGS", "spa"),
        ]
        self.info = {"tracks": self.tracks, "chapters": [{"num_entries": 3}]}

    def test_only_drop_paired_compatibility_audio(self):
        source = dict(
            self.info, tracks=self.tracks + [track(4, "audio", "AC-3", multiplexed_tracks=[1])]
        )
        with (
            patch.object(media, "check_source", return_value=100),
            patch.object(media, "identify", return_value=source),
        ):
            size, info, height = media.inspect(self.pl, Mock())
        self.assertEqual((size, info, height), (100, self.info, 1080))

    def test_reject_lost_tracks_chapters_and_runtime(self):
        for info, seconds in [
            (dict(self.info, tracks=self.tracks[:-1]), 120),
            (dict(self.info, tracks=self.tracks[:2]), 120),
            (dict(self.info, chapters=[]), 120),
            (self.info, 125),
        ]:
            with (
                self.subTest(info=info, seconds=seconds),
                patch.object(media, "identify", return_value=info),
                patch.object(
                    media, "run", return_value=json.dumps({"format": {"duration": seconds}})
                ),
                self.assertRaises(Review),
            ):
                media.convert(self.pl, self.out, self.info, Mock())
            self.assertFalse(self.out.exists())

    def fake_mkvmerge(self, code):
        """Run a real process that writes its file and messages before exiting."""
        kind = "Warning" if code == 1 else "Error"
        script = f'echo data > "$1"; echo "{kind}: sample"; exit {code}'
        popen = subprocess.Popen

        def start(args, **options):
            return popen(["sh", "-c", script, "sh", args[3]], **options)

        with (
            patch.object(media.subprocess, "Popen", start),
            patch.object(media, "validate", side_effect=self.invalid),
        ):
            return media.convert(self.pl, self.out, self.info, Mock())

    invalid = None

    def test_warnings_do_not_reject_a_valid_file(self):
        self.assertEqual(self.fake_mkvmerge(1), ["Warning: sample"])
        self.assertEqual(self.out.read_text(), "data\n")

    def test_failures_explain_themselves_and_leave_nothing_behind(self):
        with self.assertRaisesRegex(Review, "exit 2 Error: sample"):
            self.fake_mkvmerge(2)
        self.invalid = Review("runtime mismatch")
        with self.assertRaisesRegex(Review, "runtime"):
            self.fake_mkvmerge(0)
        self.assertFalse(list(self.root.glob("output*")))

    def test_preserve_untracked_partial(self):
        partial = self.out.with_suffix(".partial")
        partial.write_bytes(b"preserve")
        with self.assertRaisesRegex(Review, "partial file"):
            media.convert(self.pl, self.out, self.info, Mock())
        self.assertEqual(partial.read_bytes(), b"preserve")

    def test_reject_unexpected_stage(self):
        self.out.write_bytes(b"preserve")
        with self.assertRaises(Review):
            media.convert(self.pl, self.out, self.info, Mock())
        self.assertEqual(self.out.read_bytes(), b"preserve")

    @unittest.skipUnless(
        all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")), "requires media tools"
    )
    def test_real_playlist(self):
        bd = self.pl.parents[1]
        stream = bd / "STREAM/00001.m2ts"
        stream.parent.mkdir()
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=1920x1080:rate=24",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440",
                "-t",
                "62",
                "-map",
                "0:v",
                "-map",
                "1:a",
                "-map",
                "1:a",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-threads",
                "2",
                "-c:a",
                "ac3",
                "-ar",
                "48000",
                "-metadata:s:a:0",
                "language=eng",
                "-metadata:s:a:1",
                "language=fra",
                "-muxdelay",
                "0",
                "-f",
                "mpegts",
                "-mpegts_m2ts_mode",
                "1",
                str(stream),
            ],
            check=True,
        )
        meta = bd / "CLIPINF/00001.clpi"
        meta.parent.mkdir()
        meta.write_bytes(
            b"HDMV0200" + bytes(48) + struct.pack(">I", stream.stat().st_size // 192) + bytes(200)
        )
        # Minimal PlayItem, stream table and two chapter marks. No commercial disc data.
        item = b"00001M2TS" + bytes([0, 1, 0]) + struct.pack(">II", 0, 62 * 45000) + bytes(12)
        item += struct.pack(">H", 14) + bytes(14)
        body = struct.pack(">HHHH", 0, 1, 0, len(item)) + item
        marks = struct.pack(">H", 2) + b"".join(
            struct.pack(">BBHIHI", 0, 1, 0, t * 45000, 65535, 0) for t in (0, 30)
        )
        self.pl.write_bytes(
            b"MPLS0200"
            + struct.pack(">II", 60, 64 + len(body))
            + bytes(44)
            + struct.pack(">I", len(body))
            + body
            + struct.pack(">I", len(marks))
            + marks
        )
        _, info, height = media.inspect(self.pl, Mock())
        self.assertEqual(height, 1080)
        self.assertEqual(sum(c["num_entries"] for c in info["chapters"]), 2)
        self.assertEqual(media.convert(self.pl, self.out, info, Mock()), [])
        media.validate(self.pl, self.out, info, Mock())
        audio = [t for t in media.identify(self.out, Mock())["tracks"] if t["type"] == "audio"]
        self.assertEqual(len(audio), 2)
        self.assertGreater(self.out.stat().st_size, 0)
