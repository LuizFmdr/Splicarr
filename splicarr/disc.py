"""Conservative, read-only BDMV, VIDEO_TS and DVD image inspection and playlist matching."""

import hashlib
import json
import os
import re
from collections import defaultdict
from functools import cache
from pathlib import Path
from typing import NamedTuple

SECTOR = 2048  # DVD addresses count sectors.
DISC_NUMBER = re.compile(
    r"(?i)(?:^|[^a-z0-9]|(?<=\d))(?:d(?:isc|isk)?|bd(?!25|50|66|100)"
    r"|dvd(?![ ._-]*(?:5|9|10|14|18)(?!\d)))[ ._-]*0*(\d{1,2})(?!\d)"
)


BLOCKED_EXTENSIONS = frozenset("""
exe com scr pif cpl msi msp mst msix msixbundle appx appxbundle appinstaller
application appref-ms dll ocx sys drv gadget diagcab chm hlp lnk url website scf
library-ms search-ms settingcontent-ms bat cmd ps1 ps1xml psc1 psm1 psd1 vbs vbe vb
js jse wsf wsh wsc sct hta reg jnlp jar py pyw pl rb sh bash zsh command applescript
scpt workflow desktop run appimage apk pkg
""".split())


def blocked_file(name):
    """Match the final extension, including shortcuts disguised as video files."""
    # A colon is literal on Unix and introduces a stream on Windows.
    candidates = (name, name.partition(":")[0]) if ":" in name else (name,)
    for candidate in candidates:
        candidate = candidate.rstrip(" .").casefold()
        _, dot, ext = candidate.rpartition(".")
        if candidate == "autorun.inf" or (dot and ext in BLOCKED_EXTENSIONS):
            return f"blocked .{ext} file in disc download"
    return ""


class Review(Exception):
    """Do not attempt automatic import."""

    choices = None  # What the user can pick from when only the match is unclear.


class StaleSelection(Review):
    """The user must see current options before choosing again."""


class Gone(StaleSelection):
    """The movie was deleted from the library."""


class Later(Exception):
    """Nothing is wrong with the release. Try again at the next poll."""


def require(ok, reason):
    if not ok:
        raise Review(reason)


def discover(root):
    """Bound traversal and never follow links supplied by a download."""
    if root.is_file():
        return [open_image(root)]
    result = []
    dvds = []
    images = []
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
                disc = name.upper() in ("BDMV", "VIDEO_TS") or name.lower().endswith(".iso")
                require(not disc, "symlink inside download")
                problem = "symlink inside download"
            require(name.upper() not in ("AACS", "BDSVM"), "protected disc layout")
        for name in files:
            problem = problem or blocked_file(name)
            if not (d / name).is_file():
                problem = problem or "special file inside download"
            elif name.lower().endswith(".iso"):
                images.append(d / name)
    # Look into every image. One that is not a DVD could be another Blu-ray of the release.
    images = [open_image(image) for image in images]
    # A Blu-ray release can include a DVD copy of the same film.
    if not result:
        for d in dvds:
            require(d.name == "VIDEO_TS" and (d / "VIDEO_TS.IFO").is_file(), "incomplete VIDEO_TS")
        # Prefer an image to the folder extracted from it, which can still be growing.
        result = images + [d for d in dvds if not any(same_dvd(image, d) for image in images)]
    # Ordinary downloads may hold links. Only a disc has to be free of them.
    require(not (result and problem), problem)
    return sorted(result)


def is_dvd(playlist):
    return playlist.parent.name == "VIDEO_TS"


def image_of(disc):
    """Return the ISO image a VIDEO_TS folder is in. Its path looks like Film.iso/VIDEO_TS."""
    image = disc.parent
    return image if image.suffix.lower() == ".iso" and image.is_file() else None


def open_image(image):
    disc = image / "VIDEO_TS"
    require(not image.is_symlink(), "linked ISO image")
    require(find_in_image(image, "VIDEO_TS.IFO", inspect=True), "no DVD found in the ISO image")
    return disc


def dvd_file(path):
    """Return the file on disk that holds a DVD file, and where in it that starts and its size."""
    image = image_of(path.parent)
    if image:
        found = find_in_image(image, path.name)
        return found and (image, *found)
    return (path, 0, path.stat().st_size) if path.is_file() else None


def find_in_image(image, wanted, *, inspect=False):
    """Find a file of the VIDEO_TS folder in an ISO image. Return its position and size.

    DVD players and FFmpeg go by the UDF file system. On a DVD that has one partition, and
    each file is in one piece.
    """
    end = image.stat().st_size
    with image.open("rb") as inp:

        def read(at, size=SECTOR):
            require(at + size <= end, "incomplete ISO image")
            inp.seek(at)
            return inp.read(size)

        def number(data, at, size=4):
            return int.from_bytes(data[at : at + size], "little")

        def descriptor(block, tag):
            data = read((partition + block) * SECTOR)
            require(number(data, 0, 2) == tag, "damaged ISO image")
            return data

        def contents(block, kind):
            """Return the position and size of a folder (4) or file (5) from its entry."""
            entry = descriptor(block, 261)
            size, pieces = number(entry, 56, 8), 176 + number(entry, 168)
            step, stop = {0: 8, 1: 16}.get(entry[34] & 7), pieces + number(entry, 172)
            require(entry[27] == kind and step and stop <= SECTOR, "damaged ISO image")
            start, found = number(entry, pieces + 4) * SECTOR, 0
            for at in range(pieces, stop, step):
                length, place = number(entry, at), number(entry, at + 4) * SECTOR
                if length:
                    # The top two bits mark a piece that was never written.
                    in_order = length < 2**30 and place == start + found
                    require(in_order, "scattered file in the ISO image")
                found += length
            require(size <= found, "damaged ISO image")
            start += partition * SECTOR
            require(start + size <= end, "incomplete ISO image")
            return start, size

        # Check the entire UDF tree once during discovery, including DVD-ROM extras.
        # Later title reads only need the two directories on the path to the file.
        pending = []
        seen = set()
        remaining = 32 * 1024 * 1024

        def folder(block):
            nonlocal remaining
            """Map the names in a folder to the blocks of their entries."""
            at, size = contents(block, 4)
            require(size <= 1_000_000, "oversized folder in the ISO image")
            remaining -= size
            require(remaining >= 0, "oversized directory tree in the ISO image")
            data, at, found = read(at, size), 0, {}
            while at + 38 <= size and number(data, at, 2) == 257:
                name = at + 38 + number(data, at + 36, 2)
                after = name + data[at + 19]
                # Skip deleted files and the parent folder.
                require(after <= size, "damaged ISO image")
                if not data[at + 18] & 12:
                    code = "utf-16-be" if data[name : name + 1] == b"\x10" else "latin-1"
                    text = data[name + 1 : after].decode(code, "replace").upper()
                    child = number(data, at + 24)
                    if inspect:
                        if data[at + 18] & 2:
                            require(child not in seen and len(seen) < 8000, "invalid ISO directory tree")
                            seen.add(child)
                            pending.append(child)
                        elif reason := blocked_file(text):
                            raise Review(reason)
                    found.setdefault(text, child)
                at += after - at + 3 & ~3
            require(not any(data[at:]), "damaged ISO directory")
            return found

        anchor = read(256 * SECTOR) if end >= 257 * SECTOR else b""
        if number(anchor, 0, 2) != 2:
            return None
        found = {}
        for sector in range(min(number(anchor, 16) // SECTOR, 64)):
            data = read((number(anchor, 20) + sector) * SECTOR)
            found.setdefault(number(data, 0, 2), data)
        require(5 in found and 6 in found, "damaged ISO image")
        volume, partition = found[6], number(found[5], 188)
        blu_ray = "Blu-ray ISO images are not supported"
        require(b"*UDF Metadata Partition" not in volume, blu_ray)
        root = folder(number(descriptor(number(volume, 252), 256), 404))
        require("BDMV" not in root, blu_ray)
        if "VIDEO_TS" not in root:
            return None
        if inspect:
            require(root["VIDEO_TS"] in seen, "invalid VIDEO_TS directory")
            pending.remove(root["VIDEO_TS"])
        files = folder(root["VIDEO_TS"])
        while pending:
            folder(pending.pop())
        return contents(files[wanted], 5) if wanted in files else None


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


def index_bytes(path):
    file, at, size = dvd_file(path) or (None, 0, 0)
    require(file, f"missing {path.name}")
    require(not file.is_symlink(), "linked DVD index")
    require(size <= 4_000_000, "oversized DVD index")
    with file.open("rb") as inp:
        inp.seek(at)
        return inp.read(size)


def same_dvd(disc, other):
    """Tell if two folders hold the same disc. An index lists the address of every scene."""
    count = read_ifo(disc / "VIDEO_TS.IFO")(0x3E)
    names = ["VIDEO_TS.IFO", *(f"VTS_{n:02}_0.IFO" for n in range(1, count + 1))]
    return all(index_bytes(disc / name) == index_bytes(other / name) for name in names)


def read_ifo(path):
    """Return a bounds-checked reader of the big-endian numbers in a DVD index."""
    data = index_bytes(path)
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
    digits, rate = f"{time & 0xFFFFFF3F:08x}", time >> 6 & 3
    require(digits.isdecimal() and rate in (1, 3), "invalid DVD time")
    hours, minutes, seconds, frames = (int(digits[i : i + 2]) for i in range(0, 8, 2))
    valid = minutes < 60 and seconds < 60 and frames < (25 if rate == 1 else 30)
    require(valid, "invalid DVD time")
    seconds += hours * 3600 + minutes * 60
    return (seconds * 25 + frames) * 1800 if rate == 1 else (seconds * 30 + frames) * 3003 // 2


class Cell(NamedTuple):
    first: int  # Sectors, counted from the start of the title set.
    last_unit: int
    last: int
    ticks: int
    restarts: bool  # The clock does not continue from the previous cell.
    chapter: bool


class Title(NamedTuple):
    title_set: int
    tracks: str  # Titles can share their scenes and differ only in audio and subtitles.
    languages: dict  # Two-letter codes by stream ID.
    cells: list
    pal: bool


def skips_ahead(commands):
    """Tell if the commands before a title always jump past its first scene.

    Many titles jump on a condition, such as a chapter chosen in a menu. That is no reason
    to hold them.
    """
    line = 0
    while line < len(commands):
        command = commands[line]
        kind, compares = command >> 61, command >> 52 & 7
        action, target = command >> 48 & 15, command & 0x3FF
        line += 1
        if kind == 0 and action:
            # Go to a later line, unless that depends on something.
            if compares or action != 1 or target <= line:
                return False
            line = target - 1
        elif kind <= 3 and action and not compares:
            # Links to the top of the cell or program, or to chapter, program or cell 1.
            stays = target & 31 in (0, 1, 5) if action == 1 else action in (5, 6, 7) and target == 1
            if command >> 60 == 3 or not stays:
                return True
    return False


def stream_languages(ifo, chain):
    """Read the language of each audio and subtitle stream that a title switches on."""
    found = {}
    # Each format counts its streams from its own ID: AC-3, MPEG, LPCM and DTS.
    formats = {0: 0x80, 2: 0x1C0, 3: 0x1C0, 4: 0xA0, 6: 0x88}
    for n in range(min(ifo(0x202), 8)):
        control, first = ifo(chain + 0x0C + 2 * n), formats.get(ifo(0x204 + 8 * n, 1) >> 5)
        if control >> 15 and first:
            found.setdefault(first + (control >> 8 & 7), ifo(0x206 + 8 * n))
    # Widescreen titles can have separate subtitles for wide, letterboxed and cropped pictures.
    shifts = (16, 8, 0) if ifo(0x200) >> 10 & 3 else (24,)
    for n in range(min(ifo(0x254), 32)):
        control = ifo(chain + 0x1C + 4 * n, 4)
        for shift in shifts if control >> 31 else ():
            found.setdefault(0x20 + (control >> shift & 31), ifo(0x258 + 6 * n))
    return {stream: code.to_bytes(2, "big").decode("latin-1") for stream, code in found.items()}


def read_title(playlist):
    """Read a DVD title. Reject one whose cells do not simply play in order."""
    index = read_ifo(playlist.parent / "VIDEO_TS.IFO")
    entry = index(0xC4, 4) * SECTOR + 8 + 12 * (title_number(playlist) - 1)
    require(index(entry + 1, 1) == 1, "multi-angle title")
    title_set, title = index(entry + 6, 1), index(entry + 7, 1)
    ifo = read_ifo(playlist.parent / f"VTS_{title_set:02}_0.IFO")
    marks = ifo(0xC8, 4) * SECTOR
    marks += ifo(marks + 8 + 4 * (title - 1), 4)
    chapters = [(ifo(marks + 4 * i), ifo(marks + 4 * i + 2)) for i in range(index(entry + 2))]
    # FFmpeg reads one program chain from its start. Anything else would lose material.
    chains = {chain for chain, _ in chapters}
    require(len(chains) == 1 and chapters[0][1] == 1, "title is not one whole program chain")
    chain = ifo(0xCC, 4) * SECTOR
    chain += ifo(chain + 8 * chains.pop() + 4, 4)
    require(ifo(chain + 0xA2, 1) == 0, "shuffled title")
    commands = chain + ifo(chain + 0xE4)
    count = ifo(commands) if commands > chain else 0
    require(
        not skips_ahead([ifo(commands + 8 + 8 * i, 8) for i in range(count)]),
        "title that starts with a jump",
    )
    programs = chain + ifo(chain + 0xE6) - 1
    starts = {ifo(programs + program, 1) for _, program in chapters}
    count = ifo(chain + 3, 1)
    cells = []
    for n in range(1, count + 1):
        at = chain + ifo(chain + 0xE8) + 24 * (n - 1)
        flags = ifo(at, 1)
        # These cells also hold sectors of another version of the scene.
        require(not flags & 0xF4, "interleaved title")
        # A pause would be lost and a command can jump. After the last cell neither matters.
        require(n == count or not ifo(at + 2), "title with pauses or commands between scenes")
        cells.append(
            Cell(
                first=ifo(at + 8, 4),
                last_unit=ifo(at + 16, 4),
                last=ifo(at + 20, 4),
                ticks=dvd_ticks(ifo(at + 4, 4)),
                restarts=n == 1 or bool(flags & 2),
                chapter=n in starts,
            )
        )
    tracks = cut_id(ifo(chain + 0x0C, 144))[:8]
    pal = ifo(0x200) >> 12 & 3 == 1
    return Title(title_set, tracks, stream_languages(ifo, chain), cells, pal)


def parse(path):
    if is_dvd(path):
        title = read_title(path)
        return tuple(
            (f"{title.title_set:02}:{c.first}-{c.last}:{title.tracks}", 0, c.ticks)
            for c in title.cells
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
        try:
            items = parse(path)
        except Review as error:
            # The user can only choose from the others, so say which one this is about.
            raise Review(f"{path.name}: {error}") from None
        if items:
            result.setdefault(items, path)
    require(result, "no readable playlists")
    return result


def lengths(path, seconds):
    """Return how long a cut is as it plays and at film speed.

    PAL DVDs play most films at 25 instead of 24 frames per second. That takes 4% off.
    """
    pal = is_dvd(path) and read_title(path).pal
    return seconds, seconds * 25 / 24 if pal else seconds


def misses(path, seconds, runtime):
    """Return how many seconds a cut is off the listed runtime, as it plays and at film speed."""
    return tuple(abs(found - runtime * 60) for found in lengths(path, seconds))


def features(discs):
    """Return the lengths a film on these discs can have. Leave out short extras.

    A film can also be split across all discs, with the longest cut of each as a part.
    """
    cuts = [(Path(cut["playlist"]), cut["seconds"]) for cut in distinct_cuts(discs)]
    longest = {}
    for path, seconds in cuts:
        longest[path.parent] = max(seconds, longest.get(path.parent, 0))
    least = max(longest.values(), default=0) / 2
    found = [lengths(path, seconds) for path, seconds in cuts if seconds >= least]
    total = sum(longest.values())
    return found + [(total, total)] * (len(longest) > 1)


def choices(targets, discs, runtime=None):
    """List what the user can pick from, with the closest runtime first."""
    found = distinct_cuts(discs)
    if runtime:
        found.sort(key=lambda cut: min(misses(Path(cut["playlist"]), cut["seconds"], runtime)))
    if not targets or not found:
        return None
    return {"targets": targets, "playlists": found, "runtime": runtime}


def distinct_cuts(discs):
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
    return found


def fits(seconds, runtime):
    return abs(seconds - runtime * 60) <= max(180, runtime * 60 * 0.04)


def film_fits(played, at_film_speed, runtime):
    """Not every PAL film is sped up, so a cut may fit either way."""
    return fits(played, runtime) or abs(at_film_speed - runtime * 60) <= 180


def movie(disc, runtime):
    require(runtime and runtime > 0, "no reliable runtime")
    matches = []
    for items, path in titles(disc).items():
        if film_fits(*lengths(path, length(items)), runtime):
            matches.append(path)
    # If two cuts fit, the user decides.
    require(len(matches) == 1, f"{len(matches)} distinct cuts match movie runtime")
    return matches[0]


def split_movie(discs, runtime, root):
    """Match a film that is split across all discs of a release. Return its parts in order."""
    require(runtime and runtime > 0, "no reliable runtime")
    found = {}
    # DVD titles are copied by FFmpeg, which cannot join them.
    require(discs[0].name == "BDMV", "multiple movie discs")
    for disc in discs:
        found[disc] = sorted(((length(i), p) for i, p in titles(disc).items()), reverse=True)
        whole = any(fits(seconds, runtime) for seconds, _ in found[disc])
        require(not whole, "multiple movie discs")
    order, names = {}, set()
    for disc in discs:
        label = str(disc.relative_to(root).parent)
        numbers = disc_numbers(label)
        require(len(numbers) == 1, "missing or conflicting disc number")
        order[numbers.pop()] = disc
        names.add(without_number(label))
        totals = re.findall(r"(?i)\d[ ._-]*of[ ._-]*0*(\d{1,2})(?!\d)", label)
        require(set(map(int, totals)) <= {len(discs)}, "duplicate or missing disc number")
    require(sorted(order) == list(range(1, len(discs) + 1)), "duplicate or missing disc number")
    # Other words can name a bonus disc, another version or another film.
    require(len(names) == 1, "the disc names differ in more than the number")
    cuts = [found[order[n]] for n in sorted(order)]
    total = sum(disc[0][0] for disc in cuts)
    require(fits(total, runtime), "the longest cuts of the discs do not add up to the runtime")
    # A bonus feature can fill the gap to a wrong runtime, but it is rarely this long.
    even = all(disc[0][0] * len(cuts) * 3 >= total * 2 for disc in cuts)
    require(even, "the longest cuts of the discs differ too much to be parts of one film")
    # If any other combination fits, so does one with the runner-up of a single disc.
    unique = not any(fits(total - disc[0][0] + disc[1][0], runtime) for disc in cuts if disc[1:])
    require(unique, "several combinations of cuts match movie runtime")
    return [disc[0][1] for disc in cuts]


def disc_numbers(label):
    return set(map(int, DISC_NUMBER.findall(label)))


def without_number(label):
    return DISC_NUMBER.sub(" ", label).casefold()


def other_discs(folder):
    """Find the discs next to this one whose names differ from it only in the disc number."""
    if not disc_numbers(folder.name):
        return []
    return sorted(
        other
        for other in folder.parent.iterdir()
        if other != folder
        and disc_numbers(other.name)
        and without_number(other.name) == without_number(folder.name)
        and (other / "BDMV").is_dir()
    )


def divide(cuts, singles):
    """List the ways to split a DVD play-all into titles, at most the two with most titles.

    Up to a minute of logos can come before, between and after them.
    """

    @cache
    def ways(at):
        found, skipped = set(), 0
        while skipped <= 60 * 45000 and at < len(cuts):
            for title in singles:
                if cuts[at : at + len(title)] == title:
                    found |= {(title, *rest) for rest in ways(at + len(title))}
            skipped += cuts[at][2] - cuts[at][1]
            at += 1
        if skipped <= 60 * 45000:
            found.add(())
        return sorted(found, key=len)[-2:]

    return ways(0)


def episodes(disc, runtime):
    require(runtime and runtime >= 4, "no reliable Sonarr runtime")
    entries = titles(disc)

    def plausible(cuts):
        return 0.70 * runtime * 60 <= length(cuts) <= 1.30 * runtime * 60

    # Require a unique play-all sequence whose individual full-length cuts are
    # each also available as their own playlist.
    if disc.name == "VIDEO_TS":
        # A DVD episode has a cell for each chapter.
        singles = [cuts for cuts in entries if plausible(cuts)]
        sequences = {seq for cuts in entries for seq in divide(cuts, singles) if len(seq) >= 2}
    else:
        sequences = set()
        for cuts in entries:
            # Ignore short logos and menus.
            main = tuple((c,) for c in cuts if length((c,)) > 60)
            if len(main) >= 2 and all(plausible(c) and c in entries for c in main):
                sequences.add(main)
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
        numbers = disc_numbers(label)
        require(len(numbers) <= 1, "conflicting disc labels")
        require(numbers or len(discs) == 1, "missing disc number")
        number = min(numbers, default=1)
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
        part = dvd_file(playlist.parent / f"VTS_{title_set:02}_{n}.VOB")
        if not part:
            break
        file, start, _ = part
        require(file.resolve() == file, "linked source clip")
        # FFmpeg reads an image on from the first part, wherever the others are.
        adjoins = not files or files[-1][0] != file or sum(files[-1][1:]) == start
        require(adjoins, "scattered file in the ISO image")
        files.append(part)

    def read(sector, count):
        data, at = b"", sector * SECTOR
        for file, start, size in files:
            if at < size and len(data) < count * SECTOR:
                with file.open("rb") as inp:
                    inp.seek(start + at)
                    data += inp.read(min(count * SECTOR - len(data), size - at))
                at = size
            at -= size
        require(len(data) == count * SECTOR, f"incomplete title set {title_set}")
        return data

    return read, sum(size for _, _, size in files)


def is_navigation(data, at):
    parts = ((0x0E, b"\0\0\1\xbb"), (0x26, b"\0\0\1\xbf"), (0x400, b"\0\0\1\xbf"))
    return all(data[at + i : at + i + 4] == start for i, start in parts)


def packets(data, at):
    """Yield the kind and position of the audio, video and subtitle packets in a DVD sector.

    Reject the sector if its packets do not fill it exactly or are encrypted.
    """
    end = at + SECTOR
    require(data[at : at + 4] == b"\0\0\1\xba", "damaged DVD")
    # Besides sound and pictures, a sector can only hold padding.
    others = (0xBB, 0xBF) if is_navigation(data, at) else (0xBE,)
    at += 14
    while at + 6 <= end:
        kind, size = data[at + 3], int.from_bytes(data[at + 4 : at + 6], "big")
        require(data[at : at + 3] == b"\0\0\1", "damaged DVD")
        if kind == 0xBD or 0xC0 <= kind <= 0xEF:
            require(3 < size <= end - at - 6 and data[at + 6] >> 6 == 2, "damaged DVD")
            require(not data[at + 6] & 0x30, "encrypted DVD")
            times = {0: 0, 2: 5, 3: 10}.get(data[at + 7] >> 6, size)
            require(times <= data[at + 8] < size - 3, "damaged DVD")
            yield kind, at
        else:
            require(kind in others, "damaged DVD")
        at += 6 + size
    require(at == end, "damaged DVD")


def check_title(playlist):
    """Verify that a DVD title is in place and looks readable. The copy checks every sector."""
    title = read_title(playlist)
    title_set, cells = title.title_set, title.cells
    read, available = title_reader(playlist, title_set)
    for cell in cells:
        require(
            cell.first <= cell.last_unit <= cell.last and (cell.last + 1) * SECTOR <= available,
            f"incomplete title set {title_set}",
        )
        # Navigation packs record their own address, so a missing or shifted part shows.
        for sector in (cell.first, cell.last_unit):
            pack = read(sector, 1)
            require(
                is_navigation(pack, 0) and int.from_bytes(pack[0x2D:0x31], "big") == sector,
                f"damaged title set {title_set}",
            )
        sample = read(cell.first, min(cell.last - cell.first + 1, 128))
        for at in range(0, len(sample), SECTOR):
            list(packets(sample, at))
    return sum(cell.last - cell.first + 1 for cell in cells) * SECTOR
