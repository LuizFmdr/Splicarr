"""Conservative, read-only BDMV inspection and playlist matching."""

import hashlib
import json
import os
import re
from collections import defaultdict
from pathlib import Path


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
        for name in dirs + files:
            if (d / name).is_symlink():
                require(name.upper() != "BDMV", "symlink inside download")
                problem = "symlink inside download"
            require(name.upper() not in ("AACS", "BDSVM"), "protected disc layout")
            require(not name.lower().endswith(".iso"), "ISO requires review")
        for name in files:
            if not (d / name).is_file():
                problem = problem or "special file inside download"
    # Ordinary downloads may hold links. Only a disc has to be free of them.
    require(not (result and problem), problem)
    return sorted(result)


def parse(path):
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
    for path in sorted((disc / "PLAYLIST").glob("*.mpls")):
        items = parse(path)
        if items:
            result.setdefault(items, path)
    require(result, "no readable playlists")
    return result


def readable(disc):
    """Map every distinct cut to its playlist. Skip those automatic matching cannot read."""
    found = {}
    for path in sorted((disc / "PLAYLIST").glob("*.mpls")):
        try:
            items = parse(path)
        except Review:
            continue
        if length(items) > 60:
            found.setdefault(items, path)
    return found


def choices(targets, discs, runtime=None):
    """List every distinct cut the user can pick."""
    found = [
        {
            "playlist": str(path),
            "seconds": round(length(items)),
            "clips": len(items),
            "cut": cut_id(items),
        }
        for disc in discs
        for items, path in readable(disc).items()
    ]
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


def plausible(items, runtime):
    return 0.70 * runtime * 60 <= length(items) <= 1.30 * runtime * 60


def episodes(disc, runtime, entries=None):
    require(runtime and runtime >= 4, "no reliable Sonarr runtime")
    if entries is None:
        entries = titles(disc)

    # Ignore short logos and menus. Require a unique play-all sequence whose
    # individual full-length cuts are each also available as their own playlist.
    sequences = set()
    for cuts in entries:
        main = tuple(c for c in cuts if length((c,)) > 60)
        if len(main) >= 2 and all(plausible((c,), runtime) and (c,) in entries for c in main):
            sequences.add(main)
    require(len(sequences) == 1, f"{disc.parent.name}: ambiguous or missing play-all")
    seq = sequences.pop()
    require(len({c[0] for c in seq}) == len(seq), "repeated episode clips")
    return [entries[(c,)] for c in seq]


def numbering(discs, season_hint, root):
    groups = defaultdict(dict)
    for d in discs:
        label = str(d.relative_to(root.parent).parent)
        seasons = re.findall(r"(?i)(?:^|[^a-z0-9])s(?:eason)?[ ._-]*0*(\d{1,3})(?=[^0-9]|$)", label)
        require(len(set(map(int, seasons))) <= 1, "conflicting season labels")
        season = int(seasons[-1]) if seasons else season_hint
        require(season and (not season_hint or season == season_hint), "ambiguous season")
        numbers = re.findall(
            r"(?i)(?:^|[^a-z0-9]|(?<=\d))(?:d(?:isc|isk)?|bd(?!25|50|66|100))[ ._-]*0*(\d{1,2})(?!\d)",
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


def full_season(catalog, season):
    expected = sorted(
        (e for e in catalog if e["seasonNumber"] == season), key=lambda e: e["episodeNumber"]
    )
    require(
        expected and [e["episodeNumber"] for e in expected] == list(range(1, len(expected) + 1)),
        "incomplete season metadata",
    )
    return expected


def season_map(discs, catalog, hint, runtime, root):
    mapping = {}
    for season, group in numbering(discs, hint, root).items():
        expected = full_season(catalog, season)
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


def candidates(disc, runtime):
    """List likely episodes in play-all order, or else in playlist order."""
    entries = readable(disc)
    try:
        return episodes(disc, runtime, entries)
    except Review:
        # A play-all holds at least two plausible episodes, so it is always too long here.
        return [path for items, path in entries.items() if plausible(items, runtime)]


def suggest(targets, discs, catalog, hint, runtime, root):
    """Pre-fill the picker in disc order. Only the user can turn this into a plan."""
    guesses = {}
    mismatch = []
    try:
        require(runtime and runtime >= 4, "no reliable Sonarr runtime")
        for season, group in numbering(discs, hint, root).items():
            # Targets omit episodes that have files. Aligning with them would shift the rest.
            expected = full_season(catalog, season)
            ordered = [path for num in sorted(group) for path in candidates(group[num], runtime)]
            if len(ordered) != len(expected):
                mismatch.append(
                    f"season {season}: {len(ordered)} likely playlists for {len(expected)} episodes"
                )
            for e, path in zip(expected, ordered, strict=False):
                guesses[e["id"]] = str(path)
    except Review:
        return {}
    suggested = {t["name"]: guesses[t["episode"]] for t in targets if t["episode"] in guesses}
    return {"suggested": suggested, "mismatch": mismatch} if suggested else {}


def check_source(playlist, cuts=None):
    """Verify all referenced clips, including multi-clip movie playlists."""
    if cuts is None:
        cuts = parse(playlist)
    require(cuts and length(cuts) > 60, "empty or short playlist")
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
