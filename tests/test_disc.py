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

    def suggest(self, discs, episodes, targets=None, runtime=24, hint=2):
        catalog = [
            {"seasonNumber": 2, "episodeNumber": n, "id": 100 + n} for n in range(1, episodes + 1)
        ]
        offered = [{"name": f"E{n}", "episode": 100 + n} for n in targets or range(1, episodes + 1)]
        found = disc.suggest(offered, discs, catalog, hint, runtime, self.root)
        short = {
            name: "/".join(Path(p).relative_to(self.root).parts[::3])
            for name, p in found.get("suggested", {}).items()
        }
        return short, found.get("mismatch", [])

    def season(self):
        """Two ambiguous discs whose path order is the reverse of their numbers."""
        first = self.root / "Z_S2_D1" / "BDMV"
        second = self.root / "A_S2_D2" / "BDMV"
        for bd in (first, second):
            make_pl(bd, 2, (2, 1400))
            make_pl(bd, 1, (1, 1008), (9, 5))
            make_pl(bd, 3, (1, 1008), (9, 5), (2, 1400))
            make_pl(bd, 4, (4, 1007))
            make_pl(bd, 5, (5, 1873))
            make_pl(bd, 6, (2, 1400))
            make_pl(bd, 7, (7, 1400)).write_bytes(b"MPLS")
        return [second, first]

    def test_suggestions_follow_disc_and_playlist_order(self):
        found, mismatch = self.suggest(self.season(), 4)
        self.assertEqual(
            found,
            {
                "E1": "Z_S2_D1/00001.mpls",
                "E2": "Z_S2_D1/00002.mpls",
                "E3": "A_S2_D2/00001.mpls",
                "E4": "A_S2_D2/00002.mpls",
            },
        )
        self.assertEqual(mismatch, [])

    def test_suggestions_align_with_the_full_season(self):
        found, mismatch = self.suggest(self.season(), 4, targets=[2, 4])
        self.assertEqual(found, {"E2": "Z_S2_D1/00002.mpls", "E4": "A_S2_D2/00002.mpls"})
        self.assertEqual(mismatch, [])

    def test_suggestions_use_the_only_play_all(self):
        make_pl(self.bd, 1, (1, 1400))
        make_pl(self.bd, 2, (2, 1400))
        make_pl(self.bd, 3, (3, 1400))
        make_pl(self.bd, 4, (2, 1400), (1, 1400))
        make_pl(self.bd, 5, (5, 1400)).write_bytes(b"MPLS")
        played = {"E1": "Title_S2_D1/00002.mpls", "E2": "Title_S2_D1/00001.mpls"}
        self.assertEqual(self.suggest([self.bd], 2), (played, []))
        # Two different orders settle nothing, so playlist numbers decide.
        make_pl(self.bd, 6, (1, 1400), (2, 1400))
        numbered = {f"E{n}": f"Title_S2_D1/0000{n}.mpls" for n in (1, 2, 3)}
        self.assertEqual(self.suggest([self.bd], 3), (numbered, []))

    def test_suggestions_report_a_different_count(self):
        discs = self.season()
        found, mismatch = self.suggest(discs, 3)
        self.assertEqual(list(found), ["E1", "E2", "E3"])
        self.assertEqual(mismatch, ["season 2: 4 likely playlists for 3 episodes"])
        found, mismatch = self.suggest(discs, 6)
        self.assertEqual(list(found), ["E1", "E2", "E3", "E4"])
        self.assertEqual(len(set(found.values())), 4)
        self.assertEqual(mismatch, ["season 2: 4 likely playlists for 6 episodes"])

    def test_no_suggestions_without_a_reliable_order(self):
        discs = self.season()
        nothing = ({}, [])
        for runtime in (None, 0):
            self.assertEqual(self.suggest(discs, 4, runtime=runtime), nothing)
        self.assertEqual(self.suggest(discs, 4, hint=3), nothing)
        self.assertEqual(self.suggest(discs[:1], 2), nothing)
        unlabelled = self.root / "Bonus" / "BDMV"
        make_pl(unlabelled, 1, (1, 1400))
        self.assertEqual(self.suggest([*discs, unlabelled], 5), nothing)
        catalog = [{"seasonNumber": 2, "episodeNumber": n, "id": n} for n in (1, 3)]
        targets = [{"name": "E1", "episode": 1}]
        self.assertEqual(disc.suggest(targets, discs, catalog, 2, 24, self.root), {})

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


def make_clip(bd, ident):
    for directory in ("STREAM", "CLIPINF"):
        (bd / directory).mkdir(parents=True, exist_ok=True)
    (bd / "STREAM" / f"{ident:05}.m2ts").write_bytes(bytes(192))
    (bd / "CLIPINF" / f"{ident:05}.clpi").write_bytes(b"HDMV" + bytes(52) + (1).to_bytes(4, "big"))
