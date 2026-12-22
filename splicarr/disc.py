"""Conservative, read-only BDMV and VIDEO_TS inspection and playlist matching."""

import hashlib
import json
import os
import re
from collections import defaultdict
from pathlib import Path

SECTOR = 2048  # DVD addresses count sectors.


class Review(Exception):
    """Do not attempt automatic import."""

    choices = None  # What the user can pick from when only the match is unclear.


class StaleSelection(Review):
    """The user must see current options before choosing again."""


class Later(Exception):
    """Nothing is wrong with the release. Try again at the next poll."""


def require(ok, reason):
    if not ok:
        raise Review(reason)


def discover(root):
    """Bound traversal and never follow links supplied by a download."""
    result = []
    dvds = []
    problem = ""

    def unreadable(error):
        raise Review("unreadable download directory") from error

    for count, (directory, dirs, files) in enumerate(os.walk(root, onerror=unreadable), 1):
        d = Path(directory)
        require(count <= 8000, "large directory tree")
        if d.name.upper() == "BDMV":
            require(d.name == "BDMV" and (d / "PLAYLIST").is_dir(), "incomplete BDMV")
            require((d / "index.bdmv").is_file(), "missing disc index")
            result.append(d)
        elif d.name.upper() == "VIDEO_TS":
            dvds.append(d)
        for name in dirs + files:
            if (d / name).is_symlink():
                require(name.upper() not in ("BDMV", "VIDEO_TS"), "symlink inside download")
                problem = "symlink inside download"
            require(name.upper() not in ("AACS", "BDSVM"), "protected disc layout")
            require(not name.lower().endswith(".iso"), "ISO requires review")
        for name in files:
            if not (d / name).is_file():
                problem = problem or "special file inside download"
    # A Blu-ray release can include a DVD copy of the same film.
    if not result:
        for d in dvds:
            require(d.name == "VIDEO_TS" and (d / "VIDEO_TS.IFO").is_file(), "incomplete VIDEO_TS")
        result = dvds
    # Ordinary downloads may hold links. Only a disc has to be free of them.
    require(not (result and problem), problem)
    return sorted(result)


def is_dvd(playlist):
    return playlist.parent.name == "VIDEO_TS"


def playlists(disc):
    """List playlist files. DVD titles have none, so name them VIDEO_TS/title-01 and so on."""
    if disc.name != "VIDEO_TS":
        return sorted((disc / "PLAYLIST").glob("*.mpls"))
    index = read_ifo(disc / "VIDEO_TS.IFO")
    count = index(index(0xC4, 4) * SECTOR)
    require(count <= 99, "invalid DVD index")
    return [disc / f"title-{n:02}" for n in range(1, count + 1)]


def title_number(playlist):
    return int(playlist.name.removeprefix("title-"))


def read_ifo(path):
    """Return a bounds-checked reader of the big-endian numbers in a DVD index."""
    require(path.is_file(), f"missing {path.name}")
    require(path.stat().st_size <= 4_000_000, "oversized DVD index")
    data = path.read_bytes()
    kind = b"DVDVIDEO-VMG" if path.name == "VIDEO_TS.IFO" else b"DVDVIDEO-VTS"
    require(data.startswith(kind), "invalid DVD index")

    def number(i, n=2):
        require(i + n <= len(data), "truncated DVD index")
        return int.from_bytes(data[i : i + n], "big")

    return number


def dvd_ticks(time):
    """Convert a DVD hh:mm:ss:ff time to 45 kHz. NTSC counts 30 frames at 29.97 per second."""
    if not time:
        return 0
    hours, minutes, seconds, frames = (
        (byte >> 4) * 10 + (byte & 15) for byte in (time & 0xFFFFFF3F).to_bytes(4, "big")
    )
    seconds += hours * 3600 + minutes * 60
    rate = time >> 6 & 3
    require(rate in (1, 3), "invalid DVD time")
    return (seconds * 25 + frames) * 1800 if rate == 1 else (seconds * 30 + frames) * 3003 // 2


def dvd_cells(playlist):
    """Return the title set and its (first, last VOBU, last sector, ticks) cells in play order."""
    index = read_ifo(playlist.parent / "VIDEO_TS.IFO")
    entry = index(0xC4, 4) * SECTOR + 8 + 12 * (title_number(playlist) - 1)
    require(index(entry + 1, 1) == 1, "multi-angle title")
    title_set, title = index(entry + 6, 1), index(entry + 7, 1)
    ifo = read_ifo(playlist.parent / f"VTS_{title_set:02}_0.IFO")
    marks = ifo(0xC8, 4) * SECTOR
    marks += ifo(marks + 8 + 4 * (title - 1), 4)
    # FFmpeg reads one program chain from its start. Anything else would lose material.
    chains = {ifo(marks + 4 * i) for i in range(index(entry + 2))}
    require(len(chains) == 1 and ifo(marks + 2) == 1, "title is not one whole program chain")
    chain = ifo(0xCC, 4) * SECTOR
    chain += ifo(chain + 8 * chains.pop() + 4, 4)
    require(ifo(chain + 0xA3, 1) == 0, "shuffled title")
    first = chain + ifo(chain + 0xE8)
    cells = range(first, first + 24 * ifo(chain + 3, 1), 24)
    # Interleaved cells also hold sectors of another version of the scene.
    require(not any(ifo(at, 1) & 4 for at in cells), "interleaved title")
    return title_set, [
        (ifo(at + 8, 4), ifo(at + 16, 4), ifo(at + 20, 4), dvd_ticks(ifo(at + 4, 4)))
        for at in cells
    ]


def parse(path):
    if is_dvd(path):
        title_set, cells = dvd_cells(path)
        return tuple(
            (f"{title_set:02}:{first}-{last}", 0, ticks) for first, _, last, ticks in cells
        )
    # HDMV PlayItems use 45 kHz timestamps. Match exact cuts, not rounded lengths.
    require(path.stat().st_size <= 4_000_000, "oversized playlist")
    data = path.read_bytes()
    require(data.startswith(b"MPLS"), "invalid playlist")

    def number(i, n=2):
        require(i + n <= len(data), "truncated playlist")
        return int.from_bytes(data[i : i + n], "big")

    pos = number(8, 4)
    count = number(pos + 6)
    pos += 10
    items = []
    for _ in range(count):
        size = number(pos)
        pos += 2
        require(size >= 20 and pos + size <= len(data), "invalid play item")
        require(re.fullmatch(rb"\d{5}M2TS", data[pos : pos + 9]), "unknown clip format")
        require(not data[pos + 10] & 0x10, "multi-angle playlist")
        clip = data[pos : pos + 5].decode("ascii")
        first, last = number(pos + 12, 4), number(pos + 16, 4)
        require(last > first, "invalid clip time")
        items.append((clip, first, last))
        pos += size
    return tuple(items)


def cut_id(items):
    """Identify a cut by its ordered clips and exact in/out points."""
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


def length(items):
    return sum(end - start for _, start, end in items) / 45000


def titles(disc):
    result = {}
    for path in playlists(disc):
        items = parse(path)
        if items:
            result.setdefault(items, path)
    require(result, "no readable playlists")
    return result


def choices(targets, discs, runtime=None):
    """List every distinct cut. Skip playlists that automatic matching cannot read."""
    found = []
    for disc in discs:
        seen = set()
        for path in playlists(disc):
            try:
                items = parse(path)
            except Review:
                continue
            if length(items) > 60 and items not in seen:
                seen.add(items)
                found.append(
                    {
                        "playlist": str(path),
                        "seconds": round(length(items)),
                        "clips": len(items),
                        "cut": cut_id(items),
                    }
                )
    if runtime:
        found.sort(key=lambda cut: abs(cut["seconds"] - runtime * 60))
    return {"targets": targets, "playlists": found} if targets and found else None


def movie(disc, runtime):
    require(runtime and runtime > 0, "no reliable runtime")
    matches = [
        (items, path)
        for items, path in titles(disc).items()
        if abs(length(items) - runtime * 60) <= max(180, runtime * 60 * 0.04)
    ]
    require(len(matches) == 1, f"{len(matches)} distinct cuts match movie runtime")
    return matches[0][1]


def episodes(disc, runtime):
    require(runtime and runtime >= 4, "no reliable Sonarr runtime")
    entries = titles(disc)

    # A Blu-ray episode is one clip. A DVD episode has a cell for each chapter.
    single = [
        cuts
        for cuts, path in entries.items()
        if 0.70 * runtime * 60 <= length(cuts) <= 1.30 * runtime * 60
        and (len(cuts) == 1 or is_dvd(path))
    ]

    def split(cuts):
        """Divide a play-all into episodes. Ignore short logos and menus between them."""
        found = []
        while cuts:
            fits = [e for e in single if cuts[: len(e)] == e]
            if len(fits) > 1 or not fits and length(cuts[:1]) > 60:
                return ()
            found += fits
            cuts = cuts[len(fits[0]) if fits else 1 :]
        return tuple(found)

    # Require a unique play-all sequence whose individual full-length cuts are
    # each also available as their own playlist.
    sequences = {seq for seq in map(split, entries) if len(seq) >= 2}
    require(len(sequences) == 1, f"{disc.parent.name}: ambiguous or missing play-all")
    seq = sequences.pop()
    clips = [c[0] for cuts in seq for c in cuts]
    require(len(set(clips)) == len(clips), "repeated episode clips")
    return [entries[cuts] for cuts in seq]


def numbering(discs, season_hint, root):
    groups = defaultdict(dict)
    for d in discs:
        label = str(d.relative_to(root.parent).parent)
        seasons = re.findall(r"(?i)(?:^|[^a-z0-9])s(?:eason)?[ ._-]*0*(\d{1,3})(?=[^0-9]|$)", label)
        require(len(set(map(int, seasons))) <= 1, "conflicting season labels")
        season = int(seasons[-1]) if seasons else season_hint
        require(season and (not season_hint or season == season_hint), "ambiguous season")
        numbers = re.findall(
            r"(?i)(?:^|[^a-z0-9]|(?<=\d))(?:d(?:isc|isk)?|bd(?!25|50|66|100)"
            r"|dvd(?![ ._-]*(?:5|9|10|14|18)(?!\d)))[ ._-]*0*(\d{1,2})(?!\d)",
            label,
        )
        require(len(set(map(int, numbers))) <= 1, "conflicting disc labels")
        require(numbers or len(discs) == 1, "missing disc number")
        number = int(numbers[-1]) if numbers else 1
        require(number and number not in groups[season], "duplicate or missing disc number")
        groups[season][number] = d
    for seq in groups.values():
        require(sorted(seq) == list(range(1, len(seq) + 1)), "non-contiguous disc numbers")
    return groups


def season_map(discs, catalog, hint, runtime, root):
    mapping = {}
    for season, group in numbering(discs, hint, root).items():
        expected = sorted(
            (e for e in catalog if e["seasonNumber"] == season), key=lambda e: e["episodeNumber"]
        )
        require(
            expected
            and [e["episodeNumber"] for e in expected] == list(range(1, len(expected) + 1)),
            "incomplete season metadata",
        )
        ordered = []
        for num in sorted(group):
            require(len(ordered) < len(expected), "extra disc after complete season")
            ordered.extend(episodes(group[num], runtime))
        require(
            len(ordered) == len(expected),
            f"season {season}: {len(ordered)} titles for {len(expected)} episodes",
        )
        for e, path in zip(expected, ordered, strict=True):
            mapping[e["id"]] = path
    return mapping


def check_source(playlist, cuts=None):
    """Verify all referenced clips, including multi-clip movie playlists."""
    if cuts is None:
        cuts = parse(playlist)
    require(cuts and length(cuts) > 60, "empty or short playlist")
    if is_dvd(playlist):
        return check_title(playlist)
    size = 0
    for clip, _, _ in cuts:
        disc = playlist.parents[1]
        video = disc / "STREAM" / (clip + ".m2ts")
        meta = disc / "CLIPINF" / (clip + ".clpi")
        require(video.resolve() == video and meta.resolve() == meta, "linked source clip")
        require(video.is_file() and meta.is_file(), f"missing clip {clip}")
        with meta.open("rb") as inp:
            header = inp.read(60)
        require(header[:4] == b"HDMV" and len(header) == 60, "invalid clip info")
        size_actual = video.stat().st_size
        require(
            size_actual > 0 and size_actual == int.from_bytes(header[56:60], "big") * 192,
            f"incomplete clip {clip}",
        )
        size += size_actual
    return size


def title_reader(playlist, title_set):
    """Return a sector reader across the VOB files of a title set, and their total size."""
    files = []
    for n in range(1, 10):
        file = playlist.parent / f"VTS_{title_set:02}_{n}.VOB"
        if not file.is_file():
            break
        require(file.resolve() == file, "linked source clip")
        files.append((file, file.stat().st_size))

    def read(sector, count):
        data, at = b"", sector * SECTOR
        for file, size in files:
            if at < size and len(data) < count * SECTOR:
                with file.open("rb") as inp:
                    inp.seek(at)
                    data += inp.read(count * SECTOR - len(data))
                at = size
            at -= size
        return data

    return read, sum(size for _, size in files)


def is_navigation(sector):
    return sector[:4] == b"\0\0\1\xba" and sector[0x26:0x2A] == b"\0\0\1\xbf"


def check_title(playlist):
    """Verify that every cell of a DVD title is present, in place and readable."""
    title_set, cells = dvd_cells(playlist)
    read, available = title_reader(playlist, title_set)
    for first, last_unit, last, _ in cells:
        require(
            first <= last_unit <= last and (last + 1) * SECTOR <= available,
            f"incomplete title set {title_set}",
        )
        # Navigation packs record their own address, so a missing or shifted part shows.
        for sector in (first, last_unit):
            pack = read(sector, 1)
            require(
                is_navigation(pack) and int.from_bytes(pack[0x2D:0x31], "big") == sector,
                f"damaged title set {title_set}",
            )
        sample = read(first, min(last - first + 1, 128))
        for i in range(0, len(sample), SECTOR):
            stream = sample[i + 0x11]
            require(
                not (stream == 0xBD or 0xC0 <= stream <= 0xEF) or not sample[i + 0x14] & 0x30,
                "encrypted DVD",
            )
    return sum(last - first + 1 for first, _, last, _ in cells) * SECTOR
