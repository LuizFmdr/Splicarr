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


def make_clip(bd, ident):
    for directory in ("STREAM", "CLIPINF"):
        (bd / directory).mkdir(parents=True, exist_ok=True)
    (bd / "STREAM" / f"{ident:05}.m2ts").write_bytes(bytes(192))
    (bd / "CLIPINF" / f"{ident:05}.clpi").write_bytes(b"HDMV" + bytes(52) + (1).to_bytes(4, "big"))
