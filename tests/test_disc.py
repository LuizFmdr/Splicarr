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

    def test_reject_protected(self):
        for name in ("AACS", "bdsvm"):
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


class SplitMovieTests(unittest.TestCase):
    """A film of 184 minutes on two discs, laid out like a real release of an opera."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "Opera 2006 [2-Disc Edition]"

    def disc(self, name, *cuts):
        """Add a disc. It numbers its playlists and clips from one, like every other disc."""
        folder = self.root / name / "BDMV"
        for n, seconds in enumerate(cuts, 1):
            make_pl(folder, n, (n, seconds))
        return folder

    def match(self, runtime=184):
        paths = disc.split_movie(disc.discover(self.root), runtime, self.root)
        return [str(path.relative_to(self.root)) for path in paths]

    def held(self, reason, **options):
        with self.assertRaisesRegex(disc.Review, reason):
            self.match(**options)

    def test_parts_are_joined_in_the_order_of_the_disc_numbers(self):
        # In the order of their paths, the second disc comes first.
        self.disc("OPERA_D1", 510, 5705, 360)
        self.disc("OPERA D2", 55, 5335)
        names = [f"{name}/BDMV/PLAYLIST/00002.mpls" for name in ("OPERA_D1", "OPERA D2")]
        self.assertEqual(self.match(), names)
        self.disc("OPERA D3", 5400)
        self.assertEqual(len(self.match(runtime=274)), 3)

    def test_film_with_a_bonus_disc(self):
        self.disc("D1", 11040)
        self.disc("D2", 3600)
        self.held("multiple movie discs")
        # The film differs from a wrong runtime by exactly the length of the bonus feature.
        self.held("differ too much", runtime=244)

    def test_split_film_with_a_bonus_disc(self):
        self.disc("D1", 5705)
        self.disc("D2", 5335)
        self.disc("D3", 3600)
        self.held("do not add up")

    def test_two_cuts_or_versions_of_a_film(self):
        for other in (11040, 11060, 13000):
            with self.subTest(other=other):
                self.disc("D1", 11040)
                self.disc("D2", other)
                self.held("multiple movie discs")

    def test_different_films(self):
        self.disc("Film D1", 6600)
        self.disc("Film D2", 7200)
        self.held("do not add up")

    def test_more_than_one_combination(self):
        self.disc("D1", 5705, 5650)
        self.disc("D2", 5335)
        self.held("several combinations")
        self.disc("D1", 5705, 4000)
        self.disc("D2", 5335, 5335)
        self.held("several combinations")

    def test_only_the_longest_cut_of_a_disc_can_be_a_part(self):
        self.disc("D1", 5705)
        self.disc("D2", 5335, 7200)
        self.held("do not add up")

    def test_disc_numbers_have_to_be_complete(self):
        for first, second, reason in (
            ("D1", "D3", "duplicate or missing"),
            ("D2", "D3", "duplicate or missing"),
            ("OPERA D1", "BONUS D1", "duplicate or missing"),
            ("OPERA Disc 1 of 3", "OPERA Disc 2 of 3", "duplicate or missing"),
            ("D1", "ACT TWO", "missing or conflicting"),
            ("D1", "D2 DISC 3", "missing or conflicting"),
        ):
            with self.subTest(first=first, second=second):
                shutil.rmtree(self.root, ignore_errors=True)
                self.disc(first, 5705)
                self.disc(second, 5335)
                self.held(reason)

    def test_names_that_tell_discs_apart(self):
        for first, second in (
            ("OPERA D1", "BONUS D2"),
            ("Film A (2000) D1", "Film B (2003) D2"),
            ("OPERA Theatrical Cut D1", "OPERA Extended Cut D2"),
        ):
            with self.subTest(first=first, second=second):
                shutil.rmtree(self.root, ignore_errors=True)
                self.disc(first, 5705)
                self.disc(second, 5335)
                self.held("names differ")
        shutil.rmtree(self.root)
        self.disc("Disc 1 of 2", 5705)
        self.disc("Disc 2 of 2", 5335)
        self.assertEqual(len(self.match()), 2)

    def test_no_runtime(self):
        self.disc("D1", 5705)
        self.disc("D2", 5335)
        self.held("no reliable runtime", runtime=0)

    def test_split_dvds_are_held(self):
        make_dvd(self.root / "D1" / "VIDEO_TS", [(0, 5705)])
        make_dvd(self.root / "D2" / "VIDEO_TS", [(0, 5335)])
        self.held("multiple movie discs")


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

    def test_reason_names_the_title_that_is_not_on_offer(self):
        make_dvd(self.dvd, [(0, 4720)], [(1, 1)], [(2, 285)])
        self.patch("VIDEO_TS.IFO", 2048 + 8 + 12 + 1, b"\2")
        with self.assertRaisesRegex(disc.Review, "^title-02: multi-angle title$"):
            disc.movie(self.dvd, 82)
        offered = disc.choices([{"name": "Film"}], [self.dvd], 82)
        self.assertEqual(offered["runtime"], 82)
        self.assertEqual(
            [Path(cut["playlist"]).name for cut in offered["playlists"]], ["title-01", "title-03"]
        )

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


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "download"
        self.root.mkdir()
        self.dvd = self.root.parent / "VIDEO_TS"
        self.image = self.root / "FILM.ISO"

    def patch(self, offset, value):
        with self.image.open("r+b") as stream:
            stream.seek(offset)
            stream.write(value)

    def test_titles_match_those_in_the_folder(self):
        make_dvd(self.dvd, [(0, 3000), (1, 2900)], [(2, 90)])
        # Titles continue in the next file, and a file can end inside a cell.
        vob = self.dvd / "VTS_01_1.VOB"
        data = vob.read_bytes()
        vob.write_bytes(data[: 4 * 2048])
        (self.dvd / "VTS_01_2.VOB").write_bytes(data[4 * 2048 :])
        make_iso(self.image, self.dvd)
        (self.root / "FILM.MDS").write_bytes(b"MEDIA DESCRIPTOR")
        inside = self.image / "VIDEO_TS"
        self.assertEqual(disc.discover(self.root), [inside])
        self.assertEqual(disc.discover(self.image), [inside])
        self.assertEqual(disc.movie(inside, 100), inside / "title-01")
        self.assertEqual(
            {cut: path.name for cut, path in disc.titles(inside).items()},
            {cut: path.name for cut, path in disc.titles(self.dvd).items()},
        )
        self.assertEqual(disc.check_source(inside / "title-01"), 6 * 2048)
        read, size = disc.title_reader(inside / "title-01", 1)
        self.assertEqual((read(0, 9), size), (data, len(data)))
        with self.assertRaisesRegex(disc.Review, "incomplete title set"):
            read(8, 2)

    def test_pal_film_in_an_image(self):
        film = self.image / "VIDEO_TS" / "title-01"
        make_dvd(self.dvd, [(0, 5700)])
        make_iso(self.image, self.dvd)
        self.assertEqual(disc.movie(film.parent, 100), film)
        make_dvd(self.dvd, [(0, 5700)], [(1, 5950)])
        make_iso(self.image, self.dvd)
        with self.assertRaisesRegex(disc.Review, "2 distinct cuts"):
            disc.movie(film.parent, 100)
        make_dvd(self.dvd, [(0, 5700)], ntsc=True)
        make_iso(self.image, self.dvd)
        with self.assertRaisesRegex(disc.Review, "0 distinct cuts"):
            disc.movie(film.parent, 100)

    def test_the_folder_extracted_from_an_image_is_the_same_disc(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        copy = self.root / "FILM" / "VIDEO_TS"
        shutil.copytree(self.dvd, copy)
        self.assertEqual(disc.discover(self.root), [self.image / "VIDEO_TS"])
        # The first index of a disc can be like that of another disc in the series.
        make_dvd(copy, [(0, 5000)])
        first = "VIDEO_TS.IFO"
        self.assertEqual((copy / first).read_bytes(), (self.dvd / first).read_bytes())
        self.assertEqual(disc.discover(self.root), [copy, self.image / "VIDEO_TS"])
        (copy / "VTS_01_0.IFO").unlink()
        with self.assertRaisesRegex(disc.Review, "missing VTS_01_0.IFO"):
            disc.discover(self.root)

    def test_season_on_several_images(self):
        for folder, names in (
            ("Show S02", ("SHOW_DISC1.ISO", "SHOW_DISC2.ISO")),
            ("Show", ("Show S02 D01.iso", "Show S02 D02.iso")),
        ):
            root = self.root / folder
            root.mkdir()
            # The files come in the wrong order, and each disc has other lengths.
            for n in (1, 0):
                first, second = [(1, 1380 + n)], [(2, 1400 + n)]
                make_dvd(self.dvd, [*first, *second], second, first)
                make_iso(root / names[n], self.dvd)
            catalog = [{"seasonNumber": 2, "episodeNumber": i, "id": 100 + i} for i in range(1, 5)]
            found = disc.season_map(disc.discover(root), catalog, 2, 24, root)
            titles = ("title-03", "title-02")
            self.assertEqual(
                list(found.values()), [root / n / "VIDEO_TS" / t for n in names for t in titles]
            )
            self.assertEqual(
                [round(disc.length(disc.parse(path))) for path in found.values()],
                [1380, 1400, 1381, 1401],
            )
        # A download can also be one image, without a folder around it.
        single = root / names[0]
        self.assertEqual(
            list(disc.season_map(disc.discover(single), catalog[:2], 2, 24, single).values()),
            [single / "VIDEO_TS" / t for t in titles],
        )
        (root / names[1]).rename(root / "Show S02 extras.iso")
        with self.assertRaisesRegex(disc.Review, "missing disc number"):
            disc.season_map(disc.discover(root), catalog, 2, 24, root)

    def test_program_in_image_holds_release(self):
        make_dvd(self.dvd, [(0, 6000)])
        extra = self.dvd / "film.mkv.LnK"
        extra.write_bytes(b"placeholder")
        make_iso(self.image, self.dvd)
        for path in (self.image, self.root):
            with self.assertRaisesRegex(disc.Review, "blocked .lnk"):
                disc.discover(path)
        extra.rename(self.dvd / "film.exe.srt")
        make_iso(self.image, self.dvd)
        self.assertEqual(disc.discover(self.image), [self.image / "VIDEO_TS"])

    def test_check_literal_and_stream_names_in_folder_and_image(self):
        make_dvd(self.dvd, [(0, 6000)])
        for name, ext in (
            ("film:extras.LnK", "lnk"),
            ("film.ps1. :notes", "ps1"),
            ("AUTORUN.INF:metadata", "inf"),
        ):
            with self.subTest(name=name):
                extra = self.dvd / name
                extra.write_bytes(b"placeholder")
                make_iso(self.image, self.dvd)
                for path in (self.dvd, self.image):
                    with self.subTest(path=path):
                        with self.assertRaisesRegex(disc.Review, "blocked [.]" + ext):
                            disc.discover(path)
                extra.unlink()
        self.assertEqual(disc.blocked_file("film:extras.exe.srt"), "")

    def test_cyclic_iso_directory_goes_to_review(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        # Point the first child of VIDEO_TS back at the directory itself.
        first = 265 * 2048 + 40
        self.patch(first + 18, b"\x02")
        self.patch(first + 24, (3).to_bytes(4, "little"))
        with self.assertRaisesRegex(disc.Review, "invalid ISO directory tree"):
            disc.discover(self.image)

    def test_program_in_disc_folder_but_ignore_non_disc_downloads(self):
        tools = self.root / "Extras"
        tools.mkdir()
        (tools / "rename.PS1").write_bytes(b"placeholder")
        self.assertEqual(disc.discover(self.root), [])
        make_pl(self.root / "BDMV", 1, (1, 6000))
        with self.assertRaisesRegex(disc.Review, "blocked .ps1"):
            disc.discover(self.root)

    def test_images_that_are_not_a_dvd(self):
        make_dvd(self.dvd, [(0, 6000)])
        for size in (0, 2048, 600_000):
            self.image.write_bytes(bytes(size))
            with self.assertRaisesRegex(disc.Review, "no DVD found"):
                disc.discover(self.root)
        make_iso(self.image, self.dvd, "SETUP")
        with self.assertRaisesRegex(disc.Review, "no DVD found"):
            disc.discover(self.root)
        make_iso(self.image, self.dvd, "BDMV")
        # Not even next to a readable Blu-ray, because it could be the next disc.
        make_pl(self.root / "Film" / "BDMV", 1, (1, 6000))
        with self.assertRaisesRegex(disc.Review, "Blu-ray ISO images are not supported"):
            disc.discover(self.root)
        # A Blu-ray usually has a second kind of partition for its folders.
        make_iso(self.image, self.dvd)
        self.assertEqual(disc.discover(self.root), [self.root / "Film" / "BDMV"])
        self.patch(259 * 2048 + 451, b"*UDF Metadata Partition")
        with self.assertRaisesRegex(disc.Review, "Blu-ray ISO images are not supported"):
            disc.discover(self.root)

    def test_links(self):
        make_dvd(self.dvd, [(0, 6000)])
        outside = self.root.parent / "outside.iso"
        make_iso(outside, self.dvd)
        self.image.symlink_to(outside)
        with self.assertRaisesRegex(disc.Review, "symlink"):
            disc.discover(self.root)
        with self.assertRaisesRegex(disc.Review, "linked"):
            disc.movie(self.image / "VIDEO_TS", 100)
        self.image.unlink()
        # Inside an image, a link is an entry of another kind.
        make_iso(self.image, self.dvd)
        self.patch(entry_of(self.image, b"VTS_01_0.IFO") + 27, b"\x0c")
        with self.assertRaisesRegex(disc.Review, "damaged ISO image"):
            disc.movie(self.image / "VIDEO_TS", 100)

    def test_folder_named_like_an_image(self):
        dvd = self.image / "VIDEO_TS"
        make_dvd(dvd, [(0, 6000)])
        self.assertEqual(disc.discover(self.root), [dvd])
        self.assertEqual(disc.movie(dvd, 100), dvd / "title-01")

    def test_files_in_pieces(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        title = self.image / "VIDEO_TS" / "title-01"
        entry = entry_of(self.image, b"VTS_01_1.VOB")
        with self.image.open("rb") as stream:
            stream.seek(entry + 180)
            start = int.from_bytes(stream.read(4), "little")

        def pieces(*parts, size=0):
            made = [n.to_bytes(4, "little") for part in parts for n in part]
            self.patch(entry + 172, (4 * len(made)).to_bytes(4, "little") + b"".join(made))

        # A file near 1 GiB needs two pieces, because the length of one has 30 bits.
        pieces((2048, start), (4096, start + 1))
        self.assertEqual(disc.check_source(title), 3 * 2048)
        pieces((2048, start), (4096, start + 2))
        with self.assertRaisesRegex(disc.Review, "scattered"):
            disc.check_source(title)
        pieces((2048, start), (2**30 + 4096, start + 1))
        with self.assertRaisesRegex(disc.Review, "scattered"):
            disc.check_source(title)
        pieces((2048, start))
        with self.assertRaisesRegex(disc.Review, "damaged"):
            disc.check_source(title)
        # The longer form of a piece also names its partition.
        self.patch(entry + 34, b"\1")
        pieces((6144, start, 0, 0))
        self.assertEqual(disc.check_source(title), 3 * 2048)

        # FFmpeg expects each part of a title set right after the one before.
        vob = self.dvd / "VTS_01_1.VOB"
        data = vob.read_bytes()
        vob.write_bytes(data[:2048])
        (self.dvd / "VTS_01_2.VOB").write_bytes(data[2048:])
        make_iso(self.image, self.dvd)
        self.assertEqual(disc.check_source(title), 3 * 2048)
        (self.dvd / "VTS_01_1.VOBX").write_bytes(bytes(2048))
        make_iso(self.image, self.dvd)
        with self.assertRaisesRegex(disc.Review, "scattered"):
            disc.check_source(title)

    def test_every_truncated_image_is_held(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        whole = self.image.read_bytes()
        for size in range(255 * 2048, len(whole), 1024):
            self.image.write_bytes(whole[:size])
            with self.subTest(size=size), self.assertRaises(disc.Review):
                disc.check_source(disc.movie(disc.discover(self.root)[0], 100))

    def test_malformed_images_are_held_or_read_the_same(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        whole = self.image.read_bytes()
        entry = entry_of(self.image, b"VIDEO_TS.IFO")
        # The descriptors, the folders and the entry of one file.
        blocks = [n * 2048 for n in (256, 258, 259, *range(261, 266))] + [entry]
        held = 0
        for at in (at + n for at in blocks for n in range(480) if any(whole[at + n : at + n + 4])):
            for value in (b"\0", b"\x7f", b"\xff\xff\xff\xff"):
                self.patch(at, value)
                with self.subTest(at=at, value=value):
                    try:
                        found = disc.movie(disc.discover(self.root)[0], 100)
                        self.assertEqual(disc.check_source(found), 3 * 2048)
                    except disc.Review:
                        held += 1
                self.patch(at, whole[at : at + len(value)])
        self.assertGreater(held, 100)

    def test_damaged_or_encrypted_media(self):
        make_dvd(self.dvd, [(0, 6000)])
        make_iso(self.image, self.dvd)
        title = self.image / "VIDEO_TS" / "title-01"
        video, _ = disc.find_in_image(self.image, "VTS_01_1.VOB")
        self.patch(video + 2048 + 0x14, b"\x90")
        with self.assertRaisesRegex(disc.Review, "encrypted"):
            disc.check_source(title)
        self.patch(video + 2048 + 0x14, b"\0")
        with self.assertRaisesRegex(disc.Review, "damaged"):
            disc.check_source(title)


def make_dvd(folder, *titles, ntsc=False):
    """Write one title set. Titles list (cell, seconds). Each cell has three sectors."""
    folder.mkdir(parents=True, exist_ok=True)

    def put(data, offset, value, size):
        data[offset : offset + size] = value.to_bytes(size, "big")

    index = bytearray(2 * 2048)
    index[:12] = b"DVDVIDEO-VMG"
    put(index, 0x3E, 1, 2)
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


def make_iso(image, folder, name="VIDEO_TS"):
    """Write the files of a folder as a UDF image. Each entry and folder has its own block."""

    def block(tag, *values):
        data = bytearray(2048)
        for offset, value, size in ((0, tag, 2), *values):
            data[offset : offset + size] = value.to_bytes(size, "little")
        return data

    def entry(kind, start, size):
        return block(
            261, (27, kind, 1), (56, size, 8), (172, 8, 4), (176, size, 4), (180, start, 4)
        )

    def listing(names, first):
        # Every folder starts with a nameless entry for its parent.
        data = block(257, (18, 10, 1))[:40]
        for n, text in enumerate(names):
            text = b"\x08" + text.encode()
            data += block(257, (19, len(text), 1), (24, first + n, 4))[:38] + text
            data += bytes(-len(data) % 4)
        return data

    files = sorted(folder.iterdir())
    root, inside = listing([name], 3), listing([file.name for file in files], 5)
    root[40 + 18] = 2  # Directory flag on the root entry for VIDEO_TS.
    blocks = [
        block(256, (404, 1, 4)),
        entry(4, 2, len(root)),
        root,
        entry(4, 4, len(inside)),
        inside,
    ]
    place = len(blocks) + len(files)
    contents = [file.read_bytes() for file in files]
    for data in contents:
        blocks.append(entry(5, place, len(data)))
        place += -(-len(data) // 2048)
    anchor = block(2, (16, 3 * 2048, 4), (20, 258, 4))
    partition = block(5, (188, 261, 4), (192, place, 4))
    volume = block(6, (212, 2048, 4), (252, 0, 4), (264, 6, 4), (268, 1, 4), (440, 0x601, 2))
    with image.open("wb") as stream:
        stream.seek(256 * 2048)
        for data in (anchor, bytes(2048), partition, volume, block(8), *blocks, *contents):
            stream.write(data + bytes(-len(data) % 2048))


def entry_of(image, name):
    """Find the entry that describes a file in an image made above."""
    data = image.read_bytes()
    at = data.index(name) - 39
    return (261 + int.from_bytes(data[at + 24 : at + 28], "little")) * 2048


def make_clip(bd, ident):
    for directory in ("STREAM", "CLIPINF"):
        (bd / directory).mkdir(parents=True, exist_ok=True)
    (bd / "STREAM" / f"{ident:05}.m2ts").write_bytes(bytes(192))
    (bd / "CLIPINF" / f"{ident:05}.clpi").write_bytes(b"HDMV" + bytes(52) + (1).to_bytes(4, "big"))
