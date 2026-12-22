"""No media fixtures on disk. The integration case generates its own transport stream."""

import itertools
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from splicarr import disc, media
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

    @unittest.skipUnless(
        all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge", "dvdauthor")),
        "requires media tools and dvdauthor",
    )
    def test_real_dvd(self):
        """Author two NTSC episodes and a play-all, then compare every stream with the disc."""
        dvd = self.root / "VIDEO_TS"

        def tool(command, *args, **options):
            return subprocess.run(
                [*command.split(), *map(str, args)], check=True, capture_output=True, **options
            ).stdout

        picture = self.root / "subtitle.png"
        tool("ffmpeg -v error -f lavfi -i color=white:size=64x32 -frames:v 1", picture)
        subtitle = self.root / "subtitle.xml"
        subtitle.write_text(
            '<subpictures format="NTSC"><stream>'
            f'<spu image="{picture}" start="00:00:05.00" end="00:00:08.00"/>'
            "</stream></subpictures>"
        )
        # FFmpeg skips opening cells under a second unless told otherwise.
        # A studio logo without French audio, then two episodes. In the first episode the
        # English audio ends two seconds early and the others start 40 seconds late.
        for name, seconds, sound, late in (("logo", 5, 5, 0), ("a", 70, 68, 40), ("b", 65, 65, 0)):
            command = "ffmpeg -v error -f lavfi -i testsrc2=size=352x480:rate=30000/1001"
            command += f" -f lavfi -i sine=frequency=440,atrim=0:{sound} -itsoffset {late} -f lavfi"
            command += f" -i sine=frequency=880 -t {seconds} -map 0:v -map 1:a -map 2:a"
            command += " -map 2:a" if name != "logo" else ""
            command += " -target ntsc-dvd -s 352x480 -b:v 3000k -c:a:0 ac3 -ac 2 -ar 48000"
            command += (
                " -c:a:1 pcm_dvd" if name == "logo" else " -c:a:1 mp2 -b:a:1 128k -c:a:2 pcm_dvd"
            )
            tool(command, self.root / f"{name}-plain.mpg")
            with (self.root / f"{name}-plain.mpg").open("rb") as plain:
                vob = plain.read() if name == "logo" else tool("spumux", subtitle, stdin=plain)
            (self.root / f"{name}.mpg").write_bytes(vob)
        titles = ""
        for names in (("logo", "a", "b"), ("a",), ("b",)):
            marks = {"logo": "0,0:00.6", "a": "0,0:30", "b": "0,0:30"}
            vobs = [f'<vob file="{self.root / n}.mpg" chapters="{marks[n]}"/>' for n in names]
            titles += f"<pgc>{''.join(vobs)}</pgc>"
        script = self.root / "dvd.xml"
        script.write_text(
            f'<dvdauthor dest="{self.root}"><vmgm/><titleset><titles>'
            '<video format="ntsc" aspect="4:3"/><audio lang="en"/><audio lang="fr"/>'
            f'<audio lang="ja"/><subpicture lang="pt"/>{titles}</titles></titleset></dvdauthor>'
        )
        tool("dvdauthor -x", script, env={"VIDEO_FORMAT": "NTSC"})

        # Declare a German track that has no data, as some discs do.
        for file in (dvd / "VTS_01_0.IFO", dvd / "VTS_01_0.BUP"):
            data = bytearray(file.read_bytes())
            data[0x202:0x204] = b"\0\4"
            data[0x204 + 24 : 0x204 + 32] = data[0x204:0x20C]
            data[0x204 + 26 : 0x204 + 28] = b"de"
            table = int.from_bytes(data[0xCC:0xD0], "big") * 2048
            for n in range(3):
                at = table + 8 + 8 * n + 4
                chain = table + int.from_bytes(data[at : at + 4], "big")
                data[chain + 0x0C + 6 : chain + 0x0C + 8] = b"\x83\0"
            file.write_bytes(data)

        self.assertEqual(disc.discover(dvd), [dvd])
        source = dvd / "title-01"
        _, info, height = media.inspect(source, Mock())
        self.assertEqual(height, 480)
        self.assertEqual(sum(c["num_entries"] for c in info["chapters"]), 6)
        before = set(self.root.iterdir())
        self.assertEqual(media.convert(source, self.out, info, Mock()), [])
        self.assertEqual(set(self.root.iterdir()) - before, {self.out})
        result = media.identify(self.out, Mock())["tracks"]
        self.assertEqual(
            [(t["properties"]["codec_id"], t["properties"]["language"]) for t in result],
            [
                ("V_MPEG2", "und"),
                ("A_AC3", "eng"),
                ("A_MPEG/L2", "fre"),
                ("A_FLAC", "jpn"),
                ("S_VOBSUB", "por"),
            ],
        )

        def raw(file, stream, kind):
            codec = "pcm_s16le" if kind == "s16le" else "copy"
            command = "ffmpeg -v error -probesize 100M -analyzeduration 100M"
            return tool(f"{command} -i {file} -map 0:{stream} -c {codec} -f {kind} -")

        for stream, original, kind in (
            ("a:0", "0x80", "ac3"),
            ("a:1", "0x1c0", "mp2"),
            ("a:2", "0xa0", "s16le"),
            ("v:0", "0x1e0", "mpeg2video"),
        ):
            with self.subTest(kind=kind):
                expected = raw(dvd / "VTS_01_1.VOB", "i:" + original, kind)
                actual = raw(self.out, stream, kind)
                self.assertEqual(len(actual), len(expected))
                self.assertTrue(actual == expected)

        # Each recording restarts the disc's clock. Nothing may move because of that.
        def packets(stream):
            command = "ffprobe -v error -of json -show_chapters -show_packets -select_streams"
            found = json.loads(tool(command, stream, self.out))
            times = sorted(float(p["pts_time"]) for p in found["packets"])
            gaps = [
                t for a, b in itertools.pairwise(times) if not 0.02 < b - a < 0.11 for t in (a, b)
            ]
            return [float(c["start_time"]) for c in found["chapters"]], times, gaps

        cells = disc.parse(source)
        chapters, shown, _ = packets("s:0")
        for actual, expected in (
            (chapters, itertools.accumulate((disc.length((c,)) for c in cells[:-1]), initial=0)),
            (chapters[2::2], [5, 75]),
            (shown, [10, 80]),
            (packets("v:0")[2], []),
            (packets("a:0")[2], [73, 75]),
            (packets("a:1")[1][:1], [45]),
            (packets("a:2")[2], [5, 45]),
        ):
            for time, target in zip(actual, expected, strict=True):
                self.assertAlmostEqual(time, target, delta=0.13)
        self.assertAlmostEqual(chapters[4], chapters[2] + 70, delta=0.04)
