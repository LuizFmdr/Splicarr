import shutil
import tempfile
import unittest
from pathlib import Path

from splicarr import disc
from splicarr.worker import locate


def make_pl(folder, number, *clips):
    path = folder / "PLAYLIST" / f"{number:05}.mpls"
    path.parent.mkdir(parents=True, exist_ok=True)
    (folder / "index.bdmv").write_bytes(b"INDX0200" + bytes(64))
    b = bytearray(50)
    b[:4] = b"MPLS"
    b[8:12] = (40).to_bytes(4, "big")
    b[46:48] = len(clips).to_bytes(2, "big")
    for ident, seconds in clips:
        item = bytearray(32)
        item[:9] = f"{ident:05}M2TS".encode()
        item[16:20] = (seconds * 45000).to_bytes(4, "big")
        b += len(item).to_bytes(2, "big") + item
    path.write_bytes(b)
    return path


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "download"
        self.root.mkdir()
        self.bd = self.root / "Title_S2_D1" / "BDMV"

    def test_missing_index(self):
        make_pl(self.bd, 1, (1, 600))
        (self.bd / "index.bdmv").unlink()
        with self.assertRaisesRegex(disc.Review, "index"):
            disc.discover(self.root)

    def test_movie(self):
        p = make_pl(self.bd, 1, (22, 3200), (11, 2800))
        make_pl(self.bd, 2, (22, 3200), (11, 2800))
        make_pl(self.bd, 3, (44, 120))
        self.assertEqual(disc.movie(self.bd, 100), p)
        with self.assertRaises(disc.Review):
            disc.check_source(p)
        make_pl(self.bd, 4, (99, 6010))
        with self.assertRaises(disc.Review):
            disc.movie(self.bd, 100)

    def test_choices_skip_unreadable_playlists_and_repeated_cuts(self):
        make_pl(self.bd, 1, (1, 3000))
        close = make_pl(self.bd, 2, (2, 5900))
        make_pl(self.bd, 3, (2, 5900))
        make_pl(self.bd, 4, (3, 30))
        make_pl(self.bd, 5, (4, 6000)).write_bytes(b"MPLS")
        found = disc.choices([{"name": "Film"}], [self.bd], 100)["playlists"]
        self.assertEqual([c["seconds"] for c in found], [5900, 3000])
        self.assertEqual(
            found[0],
            {
                "playlist": str(close),
                "seconds": 5900,
                "clips": 1,
                "cut": disc.cut_id(disc.parse(close)),
            },
        )

    def test_episode_order_and_mismatch(self):
        first = make_pl(self.bd, 20, (7, 1400))
        second = make_pl(self.bd, 10, (3, 1390))
        make_pl(self.bd, 1, (7, 1400), (3, 1390), (2, 10))
        catalog = [{"seasonNumber": 2, "episodeNumber": i, "id": 100 + i} for i in (1, 2)]
        self.assertEqual(
            disc.season_map([self.bd], catalog, 2, 24, self.bd.parent), {101: first, 102: second}
        )
        with self.assertRaises(disc.Review):
            disc.season_map([self.bd], catalog[:1], 2, 24, self.bd.parent)
        make_pl(self.bd, 2, (3, 1390), (7, 1400))
        with self.assertRaises(disc.Review):
            disc.episodes(self.bd, 24)

    def test_reject_unsafe_paths(self):
        remote = Path("/incoming")
        for path in ("/incoming", "/elsewhere", "/incoming/../elsewhere", "relative"):
            with self.subTest(path=path), self.assertRaises(disc.Review):
                locate([{"outputPath": path}], remote, self.root)
        (self.root / "link").symlink_to("/")
        with self.assertRaises(disc.Review):
            locate([{"outputPath": "/incoming/link"}], remote, self.root)
        self.assertEqual(disc.discover(self.root), [])
        make_pl(self.bd, 1, (1, 600))
        with self.assertRaisesRegex(disc.Review, "symlink"):
            disc.discover(self.root)

    def test_reject_linked_disc(self):
        (self.root / "BDMV").symlink_to("/")
        with self.assertRaisesRegex(disc.Review, "symlink"):
            disc.discover(self.root)

    def test_reject_incomplete_media(self):
        p = make_pl(self.bd, 1, (1, 600))
        make_clip(self.bd, 1)
        self.assertEqual(disc.check_source(p), 192)
        (self.bd / "STREAM/00001.m2ts").write_bytes(bytes(20))
        with self.assertRaisesRegex(disc.Review, "incomplete"):
            disc.check_source(p)
        p.write_bytes(p.read_bytes()[:-1])
        with self.assertRaisesRegex(disc.Review, "play item"):
            disc.parse(p)

    def test_reject_protected_and_images(self):
        for name in ("AACS", "bdsvm", "image.ISO"):
            path = self.root / name
            path.mkdir()
            with self.assertRaises(disc.Review):
                disc.discover(self.root)
            path.rmdir()

    def test_disc_order(self):
        nested = self.root / "S9_D8" / "Show_S2_D1" / "BDMV"
        self.assertEqual(disc.numbering([nested], 2, nested.parent)[2][1], nested)
        other = self.root / "Title_S2_D2" / "BDMV"
        self.assertEqual(disc.numbering([other, self.bd], 2, self.root)[2], {1: self.bd, 2: other})
        with self.assertRaises(disc.Review):
            disc.numbering([other], 2, self.root)
        with self.assertRaises(disc.Review):
            disc.numbering([self.bd], 3, self.root)


class DvdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "download"
        self.dvd = self.root / "Title_S2_D1" / "VIDEO_TS"
        self.bd = self.root / "Title_S2_D1" / "BDMV"

    def patch(self, name, offset, value):
        data = bytearray((self.dvd / name).read_bytes())
        data[offset : offset + len(value)] = value
        (self.dvd / name).write_bytes(data)

    def test_discover(self):
        make_dvd(self.dvd, [(0, 600)])
        self.assertEqual(disc.discover(self.root), [self.dvd])
        bluray = self.root / "Film" / "BDMV"
        make_pl(bluray, 1, (1, 600))
        self.assertEqual(disc.discover(self.root), [bluray])
        shutil.rmtree(bluray.parent)
        link = self.root / "extra"
        link.symlink_to("/")
        with self.assertRaisesRegex(disc.Review, "symlink"):
            disc.discover(self.root)
        link.unlink()
        (self.dvd / "VIDEO_TS.IFO").unlink()
        with self.assertRaisesRegex(disc.Review, "incomplete VIDEO_TS"):
            disc.discover(self.root)

    def test_movie_is_the_one_distinct_cut_near_the_runtime(self):
        make_dvd(self.dvd, [(0, 3000), (1, 2900)], [(2, 90)], [(0, 3000), (1, 2900)])
        film = disc.movie(self.dvd, 100)
        self.assertEqual(film, self.dvd / "title-01")
        self.assertEqual(disc.check_source(film), 6 * 2048)
        found = disc.choices([{"name": "Film"}], [self.dvd], 100)["playlists"]
        self.assertEqual(
            [(Path(c["playlist"]).name, c["seconds"], c["clips"]) for c in found],
            [("title-01", 5900, 2), ("title-02", 90, 1)],
        )

    def test_pal_film_at_25_frames_per_second(self):
        def match(*seconds, runtime=100):
            make_dvd(self.dvd, *([(n, s)] for n, s in enumerate(seconds)))
            return disc.movie(self.dvd, runtime).name

        # A film of 100 minutes lasts 5754 seconds on a PAL DVD, one of 120 minutes 6905.
        self.assertEqual(match(5754, 1200), "title-01")
        self.assertEqual(match(6905, runtime=120), "title-01")
        # It can be three minutes shorter than listed, which is 173 seconds at this speed.
        self.assertEqual(match(5588), "title-01")
        with self.assertRaisesRegex(disc.Review, "0 distinct cuts"):
            match(5587)
        # Some films are not sped up. The limit for a longer cut stays as it is.
        self.assertEqual(match(6000), "title-01")
        self.assertEqual(match(6240), "title-01")
        with self.assertRaisesRegex(disc.Review, "0 distinct cuts"):
            match(6241)
        # An extended cut at PAL speed can be closer to the listed runtime than the right one.
        with self.assertRaisesRegex(disc.Review, "2 distinct cuts"):
            match(5950, 5754)
        found = disc.choices([{"name": "Film"}], [self.dvd], 100)["playlists"]
        self.assertEqual([c["seconds"] for c in found], [5754, 5950])
        with self.assertRaisesRegex(disc.Review, "2 distinct cuts"):
            match(6000, 5700)
        self.assertEqual(match(6500, 5754), "title-02")

    def test_only_pal_dvds_can_be_sped_up(self):
        make_dvd(self.dvd, [(0, 5700)])
        self.assertEqual(disc.movie(self.dvd, 100), self.dvd / "title-01")
        make_dvd(self.dvd, [(0, 5700)], ntsc=True)
        with self.assertRaisesRegex(disc.Review, "0 distinct cuts"):
            disc.movie(self.dvd, 100)
        make_dvd(self.dvd, [(0, 5700)], [(1, 5950)], ntsc=True)
        self.assertEqual(disc.movie(self.dvd, 100), self.dvd / "title-02")
        make_pl(self.bd, 1, (1, 5700))
        with self.assertRaisesRegex(disc.Review, "0 distinct cuts"):
            disc.movie(self.bd, 100)
        film = make_pl(self.bd, 2, (2, 5950))
        self.assertEqual(disc.movie(self.bd, 100), film)

    def test_ntsc_time_runs_slower_than_the_clock(self):
        make_dvd(self.dvd, [(0, 3600)], ntsc=True)
        self.assertAlmostEqual(disc.length(disc.parse(self.dvd / "title-01")), 3603.6)

    def test_episodes_span_several_cells(self):
        first, second = [(1, 20), (2, 1380)], [(3, 700), (4, 690)]
        make_dvd(self.dvd, [(0, 10), *first, *second, (5, 30)], second, first, [(6, 300)])
        catalog = [{"seasonNumber": 2, "episodeNumber": i, "id": 100 + i} for i in (1, 2)]
        self.assertEqual(
            disc.season_map([self.dvd], catalog, 2, 24, self.dvd.parent),
            {101: self.dvd / "title-03", 102: self.dvd / "title-02"},
        )
        make_dvd(self.dvd, first, second)
        with self.assertRaisesRegex(disc.Review, "play-all"):
            disc.episodes(self.dvd, 24)
        # The first chapter alone and both chapters together could each be the episode.
        make_dvd(self.dvd, [(1, 1300), (2, 100), (3, 1390)], [(1, 1300)], [(1, 1300), (2, 100)])
        with self.assertRaisesRegex(disc.Review, "play-all"):
            disc.episodes(self.dvd, 24)
        # A short scene could belong to the episode or be a logo before it.
        a, b, c, d = (1, 30), (2, 1200), (3, 30), (4, 1200)
        for titles in ([[a, b, c, d], [a, b], [b, c], [d]], [[b, c, d], [b], [c, d], [d]]):
            make_dvd(self.dvd, *titles)
            with self.assertRaisesRegex(disc.Review, "play-all"):
                disc.episodes(self.dvd, 20)
        make_dvd(self.dvd, [a, b, c, d], [a, b], [d])
        self.assertEqual(
            disc.episodes(self.dvd, 20), [self.dvd / "title-02", self.dvd / "title-03"]
        )

    def test_logos_of_exactly_one_minute(self):
        a, b, c, d, e = (
            (n, 0, ticks) for n, ticks in enumerate((10**7, 2340000, 201600, 158400, 10**7))
        )
        self.assertEqual(len(disc.divide((a, b, c, d, e), [(a,), (a, b), (e,)])), 2)

    def test_titles_that_cannot_be_copied_whole(self):
        for name, offset, value, reason in [
            ("VIDEO_TS.IFO", 2048 + 8 + 1, b"\2", "multi-angle"),
            ("VTS_01_0.IFO", 2048 + 12 + 2, b"\0\2", "program chain"),
            ("VTS_01_0.IFO", 2048 + 12 + 4, b"\0\2", "program chain"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xA2, b"\1", "shuffled"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC, b"\4", "interleaved"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC, b"\x50", "interleaved"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC + 2, b"\1", "pauses"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC + 3, b"\1", "commands"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC + 6, b"\x2b", "invalid DVD time"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC + 6, b"\x60", "invalid DVD time"),
            ("VTS_01_0.IFO", 4096 + 16 + 0xEC + 7, b"\x65", "invalid DVD time"),
            ("VIDEO_TS.IFO", 0, b"x", "invalid DVD index"),
            ("VTS_01_0.IFO", 0xCC, b"\xff", "truncated DVD index"),
        ]:
            with self.subTest(reason=reason, offset=offset):
                make_dvd(self.dvd, [(0, 3000), (1, 3000)])
                self.patch(name, offset, value)
                with self.assertRaisesRegex(disc.Review, reason):
                    disc.movie(self.dvd, 100)

    def test_commands_before_the_title(self):
        table = 4096 + 16 + 0x400
        for command, jumps in (
            ("2007000000000002", True),
            ("7107000200010002", True),
            ("2001000000000006", True),
            ("3006000101c00000", True),
            ("2001000000000005", False),
            ("2005000000000001", False),
            ("20a5000100030002", False),
            ("51000000c0000000", False),
            ("00b1000100030003", False),
        ):
            make_dvd(self.dvd, [(0, 3000), (1, 3000)])
            self.patch("VTS_01_0.IFO", 4096 + 16 + 0xE4, b"\4\0")
            self.patch("VTS_01_0.IFO", table + 1, b"\1")
            self.patch("VTS_01_0.IFO", table + 8, bytes.fromhex(command))
            if jumps:
                with self.assertRaisesRegex(disc.Review, "jump"):
                    disc.movie(self.dvd, 100)
            else:
                self.assertEqual(disc.movie(self.dvd, 100), self.dvd / "title-01")

        jump, go_to_3, maybe_3 = 0x2005000000000002, 0x0001000000000003, 0x00A1000100030003
        self.assertTrue(disc.skips_ahead([go_to_3, 0x7100000000010000, jump]))
        self.assertFalse(disc.skips_ahead([go_to_3, jump, 0]))
        self.assertFalse(disc.skips_ahead([maybe_3, jump, 0]))
        self.assertFalse(disc.skips_ahead([0, 0x0001000000000001]))

    def test_pause_or_command_after_the_last_scene(self):
        make_dvd(self.dvd, [(0, 3000), (1, 3000)])
        self.patch("VTS_01_0.IFO", 4096 + 16 + 0xA3, b"\1")
        self.patch("VTS_01_0.IFO", 4096 + 16 + 0xEC + 24 + 2, b"\1\1")
        self.assertEqual(disc.movie(self.dvd, 100), self.dvd / "title-01")

    def test_titles_with_the_same_scenes_and_other_tracks_are_distinct(self):
        make_dvd(self.dvd, [(0, 6000)], [(0, 6000)])
        self.assertEqual(disc.movie(self.dvd, 100), self.dvd / "title-01")
        self.patch("VTS_01_0.IFO", 4096 + 2048 + 24 + 0x0C, b"\x81")
        with self.assertRaisesRegex(disc.Review, "2 distinct cuts"):
            disc.movie(self.dvd, 100)
        found = disc.choices([{"name": "Film"}], [self.dvd], 100)["playlists"]
        self.assertEqual(len({cut["cut"] for cut in found}), 2)

    def test_linked_index(self):
        make_dvd(self.dvd, [(0, 6000)])
        index = self.dvd / "VTS_01_0.IFO"
        index.rename(self.root / "outside")
        index.symlink_to(self.root / "outside")
        with self.assertRaisesRegex(disc.Review, "linked"):
            disc.movie(self.dvd, 100)

    def test_choices_skip_titles_that_cannot_be_copied_whole(self):
        make_dvd(self.dvd, [(0, 3000)], [(1, 2000)])
        self.patch("VIDEO_TS.IFO", 2048 + 8 + 1, b"\2")
        found = disc.choices([{"name": "Film"}], [self.dvd])["playlists"]
        self.assertEqual([c["playlist"] for c in found], [str(self.dvd / "title-02")])

    def test_reject_damaged_or_encrypted_media(self):
        title = self.dvd / "title-01"
        vob = self.dvd / "VTS_01_1.VOB"
        make_dvd(self.dvd, [(0, 3000), (1, 3000)])
        data = vob.read_bytes()

        # Titles continue in the next file, and a file can end inside a cell.
        vob.write_bytes(data[: 4 * 2048])
        with self.assertRaisesRegex(disc.Review, "incomplete"):
            disc.check_source(title)
        (self.dvd / "VTS_01_2.VOB").write_bytes(data[4 * 2048 :])
        self.assertEqual(disc.check_source(title), 6 * 2048)
        vob.write_bytes(data[: 3 * 2048])
        (self.dvd / "VTS_01_2.VOB").write_bytes(data[4 * 2048 :] + bytes(2048))
        with self.assertRaisesRegex(disc.Review, "damaged"):
            disc.check_source(title)

        (self.dvd / "VTS_01_2.VOB").unlink()
        vob.write_bytes(data)
        self.patch(vob.name, 4 * 2048 + 0x14, b"\x90")
        with self.assertRaisesRegex(disc.Review, "encrypted"):
            disc.check_source(title)

    def test_disc_names(self):
        def number(*names):
            discs = [self.root / name / "VIDEO_TS" for name in names]
            return sorted(disc.numbering(discs, 2, self.root)[2])

        self.assertEqual(number("Show S02 DVD1", "Show S02 DVD 02"), [1, 2])
        self.assertEqual(number("Show S02 DVD5"), [1])
        self.assertEqual(number("Show S02 DVD9 D1", "Show S02 DVD9 D2"), [1, 2])
        with self.assertRaisesRegex(disc.Review, "missing disc number"):
            number("Show S02 DVD4", "Show S02 DVD5")


def make_dvd(folder, *titles, ntsc=False):
    """Write one title set. Titles list (cell, seconds). Each cell has three sectors."""
    folder.mkdir(parents=True, exist_ok=True)

    def put(data, offset, value, size):
        data[offset : offset + size] = value.to_bytes(size, "big")

    index = bytearray(2 * 2048)
    index[:12] = b"DVDVIDEO-VMG"
    put(index, 0xC4, 1, 4)
    put(index, 2048, len(titles), 2)
    ifo = bytearray((3 + len(titles)) * 2048)
    ifo[:12] = b"DVDVIDEO-VTS"
    put(ifo, 0xC8, 1, 4)
    put(ifo, 0xCC, 2, 4)
    put(ifo, 0x200, 0x40 if ntsc else 0x50, 1)
    marks = 8 + 4 * len(titles)
    for n, cells in enumerate(titles):
        entry = 2048 + 8 + 12 * n
        put(index, entry + 1, 1, 1)
        put(index, entry + 2, len(cells), 2)
        put(index, entry + 6, 1, 1)
        put(index, entry + 7, n + 1, 1)
        put(ifo, 2048 + 8 + 4 * n, marks, 4)
        chain = n * 2048 + 8 + 8 * len(titles)
        put(ifo, 4096 + 8 + 8 * n + 4, chain, 4)
        put(ifo, 4096 + chain + 3, len(cells), 1)
        put(ifo, 4096 + chain + 0xE6, 0xEC + 24 * len(cells), 2)
        put(ifo, 4096 + chain + 0xE8, 0xEC, 2)
        for i, (cell, seconds) in enumerate(cells):
            put(ifo, 2048 + marks, n + 1, 2)
            put(ifo, 2048 + marks + 2, i + 1, 2)
            marks += 4
            put(ifo, 4096 + chain + 0xEC + 24 * len(cells) + i, i + 1, 1)
            at = 4096 + chain + 0xEC + 24 * i
            hours, minutes = seconds // 3600, seconds // 60 % 60
            digits = f"{hours:02}{minutes:02}{seconds % 60:02}{'c0' if ntsc else '40'}"
            ifo[at + 4 : at + 8] = bytes.fromhex(digits)
            put(ifo, at + 8, cell * 3, 4)
            put(ifo, at + 16, cell * 3 + 2, 4)
            put(ifo, at + 20, cell * 3 + 2, 4)
    (folder / "VIDEO_TS.IFO").write_bytes(index)
    (folder / "VTS_01_0.IFO").write_bytes(ifo)

    vob = bytearray((max(cell for cells in titles for cell, _ in cells) + 1) * 3 * 2048)
    for sector in range(len(vob) // 2048):
        at = sector * 2048
        vob[at : at + 4] = b"\0\0\1\xba"
        # Kind and size of each packet: one of video, or the three of a navigation pack.
        parts = [(0xE0, 2028)] if sector % 3 == 1 else [(0xBB, 18), (0xBF, 980), (0xBF, 1018)]
        place = at + 14
        for kind, size in parts:
            vob[place : place + 6] = b"\0\0\1" + bytes([kind]) + size.to_bytes(2, "big")
            place += 6 + size
        if sector % 3 == 1:
            vob[at + 0x14] = 0x80
        else:
            put(vob, at + 0x2D, sector, 4)
    (folder / "VTS_01_1.VOB").write_bytes(vob)


def make_clip(bd, ident):
    for directory in ("STREAM", "CLIPINF"):
        (bd / directory).mkdir(parents=True, exist_ok=True)
    (bd / "STREAM" / f"{ident:05}.m2ts").write_bytes(bytes(192))
    (bd / "CLIPINF" / f"{ident:05}.clpi").write_bytes(b"HDMV" + bytes(52) + (1).to_bytes(4, "big"))
