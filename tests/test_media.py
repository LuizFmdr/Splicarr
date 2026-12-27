"""No media fixtures on disk. The integration case generates its own transport stream."""

import itertools
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from splicarr import disc, media
from splicarr.disc import Review
from tests.test_disc import make_dvd, make_pl

needs_dvd_tools = unittest.skipUnless(
    all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge", "dvdauthor", "genisoimage")),
    "requires media tools, dvdauthor and genisoimage",
)


needs_media_tools = unittest.skipUnless(
    all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")), "requires media tools"
)


def write_playlist(path, seconds, marks):
    """Minimal PlayItem, stream table and chapter marks. No commercial disc data."""
    item = b"00001M2TS" + bytes([0, 1, 0]) + struct.pack(">II", 0, seconds * 45000) + bytes(12)
    item += struct.pack(">H", 14) + bytes(14)
    body = struct.pack(">HHHH", 0, 1, 0, len(item)) + item
    marks = struct.pack(">H", len(marks)) + b"".join(
        struct.pack(">BBHIHI", 0, 1, 0, t * 45000, 65535, 0) for t in marks
    )
    path.write_bytes(
        b"MPLS0200"
        + struct.pack(">II", 60, 64 + len(body))
        + bytes(44)
        + struct.pack(">I", len(body))
        + body
        + struct.pack(">I", len(marks))
        + marks
    )


def pgs(*times):
    """Write PGS subtitles that show a small box at each time, for two seconds."""

    def segment(time, kind, data=b""):
        return b"PG" + struct.pack(">IIBH", time * 90000, 0, kind, len(data)) + data

    def composition(number, state, *place):
        header = struct.pack(">HHBHBBBB", 1920, 1080, 16, number, state, 0, 0, bool(place))
        return header + (struct.pack(">HBBHH", 0, 0, 0, *place) if place else b"")

    window = struct.pack(">BBHHHH", 1, 0, 100, 900, 8, 8)
    pixels = b"\0\x88\1\0\0" * 8
    picture = b"\0\0\0\xc0" + struct.pack(">I", len(pixels) + 4)[1:] + struct.pack(">HH", 8, 8)
    result = b""
    for n, time in enumerate(times):
        result += segment(time, 0x16, composition(2 * n, 0x80, 100, 900))
        result += segment(time, 0x17, window)
        result += segment(time, 0x14, b"\0\0\1\xeb\x80\x80\xff")
        result += segment(time, 0x15, picture + pixels) + segment(time, 0x80)
        result += segment(time + 2, 0x16, composition(2 * n + 1, 0))
        result += segment(time + 2, 0x17, window) + segment(time + 2, 0x80)
    return result


def tool(command, *args, **options):
    return subprocess.run(
        [*command.split(), *map(str, args)], check=True, capture_output=True, **options
    ).stdout


def understate(vob):
    """Discs with film often state that each unit ends before it does."""
    data = bytearray(vob.read_bytes())
    for at in range(0, len(data), disc.SECTOR):
        if disc.is_navigation(data, at):
            begin, end = struct.unpack_from(">II", data, at + 0x39)
            struct.pack_into(">I", data, at + 0x3D, begin + (end - begin) * 4 // 5)
    vob.write_bytes(data)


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

    def check_join(self, chapters=(0, 60, 120, 180), gaps=()):
        """Validate a joined file of 120 and 100 seconds with these chapters and missing packets."""
        second = make_pl(self.root / "D2" / "BDMV", 1, (1, 100))
        info = dict(self.info, chapters=[{"num_entries": 2}, {"num_entries": 2}])
        result = dict(self.info, chapters=[{"num_entries": 4}])
        found = {
            "format": {"duration": 220},
            "chapters": [{"start_time": str(t)} for t in chapters],
            "packets": [
                {"stream_index": n, "pts_time": str(114 + t / 10)}
                for n in range(3)
                for t in range(120)
                if (n, t) not in gaps
            ],
        }
        with (
            patch.object(media, "identify", return_value=result),
            patch.object(media, "run", return_value=json.dumps(found)),
        ):
            media.validate(self.pl, self.out, info, Mock(), [second])

    def test_reject_a_bad_seam_between_two_discs(self):
        self.check_join()
        with self.assertRaisesRegex(Review, "misplaced chapters"):
            self.check_join(chapters=(0, 1, 60, 61))
        for track in range(3):
            with self.subTest(track=track), self.assertRaisesRegex(Review, "gap"):
                self.check_join(gaps={(track, t) for t in range(60, 70)})
        with self.assertRaisesRegex(Review, "gap"):
            self.check_join(gaps={(2, t) for t in range(60, 120)})
        self.check_join(gaps={(3, t) for t in range(120)})

    def test_reject_parts_with_different_tracks(self):
        second = make_pl(self.root / "D2" / "BDMV", 1, (1, 100))
        video, english, french, spanish = self.tracks
        for name, tracks in {
            "same": self.tracks,
            "order": [video, dict(english, id=2), dict(french, id=1), spanish],
            "missing": self.tracks[:-1],
            "codec": [video, dict(english, codec="DTS"), french, spanish],
            "language": [*self.tracks[:-1], track(3, "subtitles", "PGS", "ita")],
            "channels": [
                *self.tracks[:2],
                track(2, "audio", "AC-3", "fra", audio_channels=2),
                spanish,
            ],
            "picture": [track(0, "video", "AVC", pixel_dimensions="1440x1080"), *self.tracks[1:]],
        }.items():
            infos = [dict(self.info), dict(self.info, tracks=tracks)]
            with (
                self.subTest(name=name),
                patch.object(media, "check_source", return_value=100),
                patch.object(media, "identify", side_effect=infos),
                patch.object(media, "clip_setups", return_value={"same"}),
            ):
                if name != "same":
                    with self.assertRaisesRegex(Review, "tracks of the discs differ"):
                        media.inspect(self.pl, Mock(), [second])
                    continue
                size, info, _ = media.inspect(self.pl, Mock(), [second])
                self.assertEqual(size, 200)
                self.assertEqual(info["chapters"], [{"num_entries": 3}] * 2)

    def write_disc(self, name, seconds, languages=("eng", "fra"), marks=(0, 30), settings="ref=1"):
        """Encode a disc with a picture, two audio and two PGS tracks. Return its playlist."""
        bd = self.root / name / "BDMV"
        stream = bd / "STREAM/00001.m2ts"
        for folder in ("STREAM", "CLIPINF", "PLAYLIST"):
            (bd / folder).mkdir(parents=True)
        subtitle = self.root / f"{name}.sup"
        subtitle.write_bytes(pgs(0, seconds - 10))
        command = "ffmpeg -v error -f lavfi -i testsrc2=size=1920x1080:rate=5 -f lavfi -i sine"
        command += f" -i {subtitle} -i {subtitle} -t {seconds} -map 0:v -map 1:a -map 1:a -map 2"
        command += f" -map 3 -c:v libx264 -preset ultrafast -threads 2 -x264-params {settings}"
        command += " -c:a ac3 -ar 48000 -c:s copy -muxdelay 0 -f mpegts -mpegts_m2ts_mode 1"
        for kind in "as":
            for n, language in enumerate(languages):
                command += f" -metadata:s:{kind}:{n} language={language}"
        tool(command, stream)
        size = struct.pack(">I", stream.stat().st_size // 192)
        (bd / "CLIPINF/00001.clpi").write_bytes(b"HDMV0200" + bytes(48) + size + bytes(200))
        (bd / "index.bdmv").write_bytes(b"INDX0200" + bytes(64))
        write_playlist(bd / "PLAYLIST/00001.mpls", seconds, marks)
        return bd / "PLAYLIST/00001.mpls"

    @needs_media_tools
    def test_real_film_on_two_discs(self):
        with ThreadPoolExecutor(2) as pool:
            first, second, swapped, other = pool.map(
                lambda options: self.write_disc(**options),
                (
                    {"name": "D1", "seconds": 62},
                    {"name": "D2", "seconds": 64, "marks": (0, 20, 40)},
                    {"name": "swapped", "seconds": 61, "languages": ("fra", "eng")},
                    {"name": "other", "seconds": 61, "settings": "ref=3:cabac=1"},
                ),
            )
        # A playlist can go on with a clip whose tracks have other languages or speakers.
        self.assertEqual(len(media.clip_setups(first, Mock())), 1)
        folder = first.parents[1]
        original, clip = folder / "STREAM/00001.m2ts", folder / "STREAM/00002.m2ts"
        make_pl(folder, 2, (1, 62), (2, 62))
        command = f"ffmpeg -y -v error -i {original} -t 5 -map 0 -c copy"
        for change in (
            "-metadata:s:a:1 language=eng",
            "-c:a:1 ac3 -ac 3 -channel_layout:a:1 2.1",
            "-c:a:1 ac3 -ac 3 -channel_layout:a:1 3.0",
        ):
            tool(f"{command} {change} -f mpegts -mpegts_m2ts_mode 1", clip)
            setups = media.clip_setups(folder / "PLAYLIST/00002.mpls", Mock())
            self.assertEqual(len(setups), 2, change)
            kinds = json.loads(max(setups, key=lambda s: "2.1" in s or "3.0" in s))[1]
            if "-ac" in change:
                self.assertIn(change[-3:], [s.get("channel_layout") for s in kinds])
        clip.unlink()
        (folder / "PLAYLIST/00002.mpls").unlink()
        with self.assertRaisesRegex(Review, "tracks of the discs differ"):
            media.inspect(first, Mock(), [swapped])
        # mkvmerge joins these without a warning, and the second part does not decode.
        with self.assertRaisesRegex(Review, "tracks or video settings"):
            media.inspect(first, Mock(), [other])

        size, info, _ = media.inspect(first, Mock(), [second])
        self.assertEqual(size, sum(disc.check_source(p) for p in (first, second)))
        self.assertEqual(media.convert(first, self.out, info, Mock(), [second]), [])
        media.validate(first, self.out, info, Mock(), [second])

        def pictures(file):
            lines = tool(f"ffmpeg -v error -i {file} -map 0:v -f framemd5 -").decode().splitlines()
            return [line.split(",")[-1] for line in lines if not line.startswith("#")]

        sources = [p.parents[1] / "STREAM/00001.m2ts" for p in (first, second)]
        self.assertEqual(pictures(self.out), [*pictures(sources[0]), *pictures(sources[1])])
        found = json.loads(tool("ffprobe -v error -of json -show_chapters -show_packets", self.out))
        starts = [float(c["start_time"]) for c in found["chapters"]]
        for actual, expected in zip(starts, (0, 30, 62, 82, 102), strict=True):
            self.assertAlmostEqual(actual, expected, delta=0.1)
        for n in (3, 4):
            # Each subtitle has a packet to show it and one to remove it two seconds later.
            shown = [float(p["pts_time"]) for p in found["packets"] if p["stream_index"] == n]
            for actual, expected in zip(shown[::2], (0, 52, 62, 116), strict=True):
                self.assertAlmostEqual(actual, expected, delta=0.1)

    @needs_media_tools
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
        write_playlist(self.pl, 62, (0, 30))
        _, info, height = media.inspect(self.pl, Mock())
        self.assertEqual(height, 1080)
        self.assertEqual(sum(c["num_entries"] for c in info["chapters"]), 2)
        self.assertEqual(media.convert(self.pl, self.out, info, Mock()), [])
        media.validate(self.pl, self.out, info, Mock())
        audio = [t for t in media.identify(self.out, Mock())["tracks"] if t["type"] == "audio"]
        self.assertEqual(len(audio), 2)
        self.assertGreater(self.out.stat().st_size, 0)

    def check_image(self, dvd, info):
        """Put the disc in an ISO image. Its title has to give the MKV that the folder gave."""
        image, folder = self.root / "disc.iso", self.root / "disc"
        folder.mkdir()
        dvd.rename(folder / "VIDEO_TS")
        extras = folder / "Extras" / "Tools"
        extras.mkdir(parents=True)
        (extras / "Install.EXE").write_bytes(b"placeholder")
        tool("genisoimage -quiet -udf -o", image, folder)
        with self.assertRaisesRegex(Review, "blocked .exe"):
            disc.discover(image)
        shutil.rmtree(folder / "Extras")
        tool("genisoimage -quiet -dvd-video -o", image, folder)
        (folder / "VIDEO_TS").rename(dvd)
        folder.rmdir()
        (inside,) = disc.discover(image)
        self.assertEqual(disc.titles(inside).keys(), disc.titles(dvd).keys())
        _, described, _ = media.inspect(inside / "title-01", Mock())
        self.assertEqual(described, info)
        output = self.root / "image.mkv"
        self.assertEqual(media.convert(inside / "title-01", output, described, Mock()), [])
        image.unlink()

        def contents(file):
            # FFmpeg can mix the same packets of the tracks in another order each time.
            command = "ffprobe -v error -of json -show_chapters -show_packets -show_data_hash md5"
            found = json.loads(tool(command, file))
            fields = ("stream_index", "pts", "dts", "duration", "flags", "data_hash")
            packets = sorted([str(p.get(field)) for field in fields] for p in found["packets"])
            return found["chapters"], packets

        self.assertTrue(contents(output) == contents(self.out))
        output.unlink()

    @needs_dvd_tools
    def test_real_dvd(self):
        """Author two NTSC episodes and a play-all, then compare every stream with the disc."""
        dvd = self.root / "VIDEO_TS"
        # Fine detail makes each subtitle fill several sectors, mixed with the other language.
        picture = self.root / "subtitle.png"
        noise = "color=black:size=320x64,geq=lum='255*mod(floor(X*X/7)+Y*Y,2)':cb=128:cr=128"
        tool("ffmpeg -v error -f lavfi -i", noise, "-frames:v", 1, picture)
        subtitle = self.root / "subtitle.xml"
        subtitle.write_text(
            '<subpictures format="NTSC"><stream>'
            f'<spu image="{picture}" start="00:00:05.00" end="00:00:08.00"/>'
            "</stream></subpictures>"
        )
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
            if name != "logo":
                vob = tool("spumux -s 1", subtitle, input=vob)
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
            f'<audio lang="zh"/><subpicture lang="pt"/><subpicture lang="iw"/>{titles}</titles>'
            "</titleset></dvdauthor>"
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
        self.assertFalse(disc.read_title(source).pal)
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
                # FFmpeg names neither of these languages.
                ("A_FLAC", "chi"),
                ("S_VOBSUB", "por"),
                ("S_VOBSUB", "heb"),
            ],
        )
        self.check_image(dvd, info)
        private = bytes.fromhex(result[4]["properties"]["codec_private_data"])
        self.assertRegex(private, rb"^size: 352x480\npalette: ([0-9a-f]{6}(, |\s*$)){16}")

        def raw(file, stream, kind):
            codec = "pcm_s16le" if kind == "s16le" else "copy"
            command = "ffmpeg -v error -probesize 100M -analyzeduration 100M"
            return tool(f"{command} -i {file} -map 0:{stream} -c {codec} -f {kind} -")

        for stream, original, kind in (
            ("a:0", "0x80", "ac3"),
            ("a:1", "0x1c0", "mp2"),
            ("a:2", "0xa0", "s16le"),
            ("v:0", "0x1e0", "mpeg2video"),
            ("s:0", "0x20", "data"),
            ("s:1", "0x21", "data"),
        ):
            with self.subTest(kind=kind):
                expected = raw(dvd / "VTS_01_1.VOB", "i:" + original, kind)
                actual = raw(self.out, stream, kind)
                self.assertEqual(len(actual), len(expected))
                self.assertTrue(actual == expected)

        # Each recording restarts the disc's clock. Nothing may move because of that.
        def packets(stream, file=self.out):
            command = "ffprobe -v error -of json -show_chapters -show_packets -select_streams"
            found = json.loads(tool(command, stream, file))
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
            (packets("s:1")[1], [10, 80]),
            (packets("v:0")[2], []),
            (packets("a:0")[2], [73, 75]),
            (packets("a:1")[1][:1], [45]),
            (packets("a:2")[2], [5, 45]),
        ):
            for time, target in zip(actual, expected, strict=True):
                self.assertAlmostEqual(time, target, delta=0.13)
        self.assertAlmostEqual(chapters[4], chapters[2] + 70, delta=0.04)

        understate(dvd / "VTS_01_1.VOB")
        film = self.out.with_name("film.mkv")
        media.convert(source, film, info, Mock())
        for stream in ("v:0", "a:0", "a:1", "a:2", "s:0", "s:1"):
            with self.subTest(film=stream):
                for actual, expected in zip(
                    packets(stream, film)[:2], packets(stream)[:2], strict=True
                ):
                    self.assertEqual(len(actual), len(expected))
                    self.assertLess(max(abs(a - b) for a, b in zip(actual, expected)), 0.02)

    def author(self, kind, vobs):
        script = self.root / "dvd.xml"
        script.write_text(
            f'<dvdauthor dest="{self.root}"><vmgm/><titleset><titles><pgc>{vobs}</pgc></titles>'
            "</titleset></dvdauthor>"
        )
        tool("dvdauthor -x", script, env={"VIDEO_FORMAT": kind})
        return self.root / "VIDEO_TS" / "title-01"

    def picture_times(self):
        command = "ffprobe -v error -of csv=p=0 -select_streams v -show_entries packet=pts_time"
        return sorted(float(t.strip(",")) for t in tool(command, self.out).decode().split())

    @needs_dvd_tools
    def test_real_pal_dvd_with_early_sound_and_few_picture_times(self):
        whole, plain = self.root / "whole.mkv", self.root / "plain.mpg"
        command = "ffmpeg -v error -f lavfi -i testsrc2=size=720x576:rate=25 -f lavfi -i sine -t 65"
        command += " -c:v mpeg2video -g 15 -bf 2 -b:v 1000k -c:a ac3 -ar 48000 -ac 2"
        tool(command, whole)
        command = f"ffmpeg -v error -itsoffset 0.165 -i {whole} -i {whole} -map 0:v -map 1:a"
        tool(command + " -c copy -f dvd -muxrate 10080000 -packetsize 2048", plain)
        source = self.author("PAL", f'<vob file="{plain}" chapters="0,0:30"/>')
        _, info, height = media.inspect(source, Mock())
        self.assertEqual(height, 576)
        self.assertTrue(disc.read_title(source).pal)
        media.convert(source, self.out, info, Mock())
        times = self.picture_times()
        self.assertAlmostEqual(times[0], 0.165, delta=0.02)
        self.assertEqual(len(times), 1625)
        self.assertTrue(all(0.038 < b - a < 0.042 for a, b in itertools.pairwise(times)))
        found = json.loads(tool("ffprobe -v error -of json -show_chapters", self.out))["chapters"]
        first, second = (float(c["start_time"]) for c in found)
        self.assertEqual(first, 0)
        self.assertLess(min(abs(second - t) for t in times), 0.002)

    @needs_dvd_tools
    def test_real_dvd_of_short_recordings(self):
        # At the low rate most pictures carry no time, often including the last one.
        for seconds, rate in ((0.48, 3000), (0.6, 300)):
            with self.subTest(rate=rate):
                for name, length in (("short", seconds), ("long", 64)):
                    command = "ffmpeg -y -v error -f lavfi -i testsrc2=size=720x480:rate=30000/1001"
                    command += f" -f lavfi -i sine -t {length} -target ntsc-dvd -b:v {rate}k"
                    tool(command + " -minrate 0 -ac 2", self.root / f"{name}.mpg")
                names = ["short"] * 8 + ["long"]
                vobs = "".join(f'<vob file="{self.root}/{name}.mpg"/>' for name in names)
                shutil.rmtree(self.root / "VIDEO_TS", ignore_errors=True)
                source = self.author("NTSC", vobs)
                understate(self.root / "VIDEO_TS" / "VTS_01_1.VOB")
                _, info, _ = media.inspect(source, Mock())
                self.out.unlink(missing_ok=True)
                media.convert(source, self.out, info, Mock())
                steps = [b - a for a, b in itertools.pairwise(self.picture_times())]
                self.assertGreater(min(steps), 0.03)
                self.assertLess(max(steps), 0.055)

    def test_dvd_scenes_without_a_chapter_mark(self):
        dvd = self.root / "VIDEO_TS"
        make_dvd(dvd, [(0, 3000), (1, 3000)])
        chapters, _ = media.copy_title(dvd / "title-01", self.root / "both.vob", Mock())
        self.assertEqual(len(chapters), 3)
        index = bytearray((dvd / "VIDEO_TS.IFO").read_bytes())
        index[2048 + 8 + 3] = 1
        (dvd / "VIDEO_TS.IFO").write_bytes(index)
        chapters, _ = media.copy_title(dvd / "title-01", self.root / "one.vob", Mock())
        self.assertEqual(len(chapters), 2)

    def test_sound_that_looks_like_navigation(self):
        dvd = self.root / "VIDEO_TS"
        make_dvd(dvd, [(0, 3000)])
        data = bytearray((dvd / "VTS_01_1.VOB").read_bytes())
        for at in (0x26, 0x400):
            data[2048 + at : 2048 + at + 4] = b"\0\0\1\xbf"
        (dvd / "VTS_01_1.VOB").write_bytes(data)
        media.copy_title(dvd / "title-01", self.root / "copy.vob", Mock())
        self.assertEqual((self.root / "copy.vob").read_bytes(), data[2048:4096])

    def test_end_of_a_recording_with_short_units(self):
        # The last unit runs from 45000 and claims to end at 81000.
        for seconds, picture, end in ((1, None, 90000), (3000, None, 81000), (3000, 87000, 90003)):
            with self.subTest(seconds=seconds, picture=picture):
                dvd = self.root / f"{seconds}-{picture}" / "VIDEO_TS"
                make_dvd(dvd, [(0, seconds), (1, seconds)])
                data = bytearray((dvd / "VTS_01_1.VOB").read_bytes())
                for sector, unit in ((0, (0, 36000)), (2, (45000, 81000)), (3, (0, 45000))):
                    struct.pack_into(">II", data, sector * 2048 + 0x39, *unit)
                if picture:
                    data[2048 + 0x15 : 2048 + 0x17] = b"\x80\5"
                    media.shift_time(data, 2048 + 0x17, picture)
                (dvd / "VTS_01_1.VOB").write_bytes(data)
                marks, _ = media.copy_title(dvd / "title-01", dvd.parent / "copy.vob", Mock())
                self.assertEqual(marks[1] - marks[0], end)

    def test_every_dvd_sector_is_checked(self):
        for position, value, reason in (
            (0x14, b"\x90", "encrypted"),
            (0, bytes(4), "damaged"),
            (0x0E, bytes(4), "damaged"),
            (0x11, b"\xbc", "damaged"),
            (0x11, b"\xbf", "damaged"),
            (0x12, b"\1\0", "damaged"),
            (0x14, b"\0", "damaged"),
            (0x12, (2028 - 5).to_bytes(2, "big"), "damaged"),
            (0x15, b"\x80", "damaged"),
        ):
            with self.subTest(position=position, value=value):
                dvd = self.root / f"{position}-{value.hex()}" / "VIDEO_TS"
                make_dvd(dvd, [(0, 3000), (1, 3000)])
                media.copy_title(dvd / "title-01", dvd.parent / "whole.vob", Mock())
                data = bytearray((dvd / "VTS_01_1.VOB").read_bytes())
                data[4 * 2048 + position : 4 * 2048 + position + len(value)] = value
                (dvd / "VTS_01_1.VOB").write_bytes(data)
                with self.assertRaisesRegex(disc.Review, reason):
                    media.copy_title(dvd / "title-01", dvd.parent / "broken.vob", Mock())
