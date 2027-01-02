"""Check external subtitles against the sound of their videos and repair them."""

import bisect
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from itertools import pairwise
from pathlib import Path

from . import transcript
from .arr import NoRedirect

VIDEOS = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".webm"}
SUBTITLES = {".srt", ".ass", ".ssa", ".vtt"}
CLOSE = 500  # ms. Smaller errors are hard to notice, and measuring speech is not exact.
SETTLED = 300  # ms. A repaired file may measure this far off before it is held.
# An uncertain answer this close and this strong is still the right episode. Of 132 wrong
# pairings in one season none reached 3.9, but one in thirteen landed within the 3 seconds.
PLAUSIBLE_MS, PLAUSIBLE_SIGMA = 3000, 4.5
DOWNLOADS = 3  # replacements requested from Bazarr per subtitle
RETRY = 6 * 3600  # seconds before asking again when Bazarr has nothing to offer
ARRIVAL = 3600  # seconds a replacement may take before the original is put back
SURE = 0.8  # share of lines that must land within half a second to trust a transcript
SHOWN = 0.5  # share of words heard while they are shown. Right times gave 0.72 or more.
# Share of heard phrases that a subtitle holds, in any order, to be the text of a video. In a
# show of short cartoons the right file had 0.5 to 0.9 and every other one less than 0.2.
KNOWN = 0.35
# Share of lines that may get their place from the lines around them without another listen.
# These are the lines that Whisper hears badly, so a few of them prove nothing either way.
GUESSED = 0.25
RESCAN = 600  # seconds between looks for new files
PUT_BACK = ", original put back"  # in the detail of a file for as long as it is that copy
STAMP = re.compile(rb"(\d{1,3}):(\d\d):(\d\d)[,.](\d{3})")


class Unreadable(Exception):
    """LAPSE could not read the video or the subtitle."""


def ms(match):
    hours, minutes, seconds, rest = map(int, match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + rest


def stamp(value):
    value = max(0, value)
    return b"%02d:%02d:%02d,%03d" % (
        value // 3600000,
        value // 60000 % 60,
        value // 1000 % 60,
        value % 1000,
    )


def timing(line):
    return b"-->" in line and len(STAMP.findall(line)) >= 2


def cues(data):
    """Start and end of every SRT cue. Working on bytes keeps the text encoding intact."""
    return [
        tuple(ms(m) for m in list(STAMP.finditer(line))[:2])
        for line in data.splitlines()
        if timing(line)
    ]


def texts(data):
    """The text of every SRT cue, in the order of cues()."""
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        lines = data.decode("cp1252", errors="replace").splitlines()
    found, inside = [], False
    for line in lines:
        if timing(line.encode()):
            found.append([])
            inside = True
        elif inside and line.strip():
            found[-1].append(line)
        else:
            inside = False
    return ["\n".join(block) for block in found]


def retime(data, times):
    """Write new cue times. Lines stay in order and never start to overlap."""
    old = cues(data)
    placed = []
    for n, (start, end) in enumerate(times):
        begin = max(start, placed[-1][0]) if placed else start
        if placed and old[n - 1][1] <= old[n][0]:
            placed[-1][1] = min(placed[-1][1], begin)
        placed.append([begin, max(begin, end)])
    waiting = iter(placed)
    lines = []
    for line in data.splitlines(keepends=True):
        if timing(line):
            pair = iter(next(waiting))
            line = STAMP.sub(lambda _, pair=pair: stamp(next(pair)), line, count=2)
        lines.append(line)
    return b"".join(lines)


def pick(data, order):
    """An SRT file with only these cues, in this order. Their times stay as they were."""
    lines = data.splitlines(keepends=True)
    marks = [n for n, line in enumerate(lines) if timing(line)]
    blocks = []
    for number, cue in enumerate(order, 1):
        first = marks[cue]
        # The line before the next time is the number of that cue.
        last = marks[cue + 1] - 1 if cue + 1 < len(marks) else len(lines)
        end = b"\r\n" if lines[first].endswith(b"\r\n") else b"\n"
        text = b"".join(lines[first:last]).rstrip(b"\r\n")
        blocks.append(b"%d" % number + end + text + end)
    return end.join(blocks) if blocks else b""


def distance(points, value):
    i = bisect.bisect(points, value)
    return min(abs(p - value) for p in points[max(0, i - 1) : i + 1])


def place_cuts(times, speech, splits, offsets, reach=20):
    """Move each backward jump to the cue where it fits the speech best.

    LAPSE can cut a few cues early, which pushes them onto the lines before. Only a pause
    between cues can absorb a backward jump, so overlap counts against a position. Forward
    jumps leave no such trace and LAPSE places those better, so they stay where they are.
    """
    starts, ends = [s for s, _ in speech], [e for _, e in speech]

    def miss(cue, by):
        start, end = times[cue]
        return min(1000, distance(starts, start + by)) + min(1000, distance(ends, end + by))

    placed = []
    for n, split in enumerate(splits):
        before, after = offsets[n], offsets[n + 1]
        if after >= before:
            placed.append(split)
            continue
        first = max((placed[-1] if placed else 0) + 1, split - reach)
        last = min(splits[n + 1] if n + 1 < len(splits) else len(times), split + reach)
        cost = sum(miss(i, after) for i in range(first, last))
        options = []
        for i in range(first, last):
            pause = times[i][0] - times[i - 1][1]
            overlap = max(0, before - after - max(0, pause))
            options.append((cost + overlap, abs(i - split), i))
            cost += miss(i, before) - miss(i, after)
        placed.append(min(options)[2])
    return placed


def speech_cache(video, state):
    info = video.stat()
    key = hashlib.sha256(f"{video}|{info.st_size}|{info.st_mtime_ns}".encode()).hexdigest()
    # shortcut: speech files of deleted videos stay (about 10 KB each), prune if that adds up.
    return state / "speech" / key[:32]


def speech_in(video, state):
    """The stretches of speech LAPSE found in a video it has listened to."""
    return [
        tuple(map(int, line.split()[:2]))
        for file in speech_cache(video, state).glob("*.spans")
        for line in file.read_text().splitlines()[1:]
    ]


def measure(video, name, data, state, quick=False):
    """Line a subtitle up against the sound. Returns the LAPSE report and the moved subtitle.

    The video's own subtitle tracks are ignored. Many external files were extracted from
    them, so they share the same mistakes and always look perfect. A quick run tries one
    offset for the whole file. That is enough to rule out a wrong episode.
    """
    cache = speech_cache(video, state)
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / ("in" + Path(name).suffix.lower())
        output = source.with_stem("out")
        source.write_bytes(data)
        result = subprocess.run(
            ["nice", "-n", "10", "lapse", str(video), str(source), "--no-embedded", "--json"]
            + ["nosplit"] * quick
            + ["--threads", "2", "--no-backup", "--no-sidecar", "--output", str(output)],
            env={**os.environ, "LAPSE_CACHE": str(cache)},
            check=False,
            capture_output=True,
            timeout=3600,
        )
        # 2 is too few lines and 3 is an uncertain answer. Both come with a report.
        if result.returncode not in (0, 2, 3):
            lines = result.stderr.decode(errors="replace").split("\n")
            raise Unreadable("".join([line for line in lines if line][-1:])[:200])
        report = json.loads(result.stdout)
        moved = output.read_bytes() if output.exists() else data
    if report["verdict"] != "solid":
        return report, None
    if report["parts"] > 1 and report["ratio"] == 1 and source.suffix == ".srt":
        times = cues(data)
        speech = speech_in(video, state)
        if speech and len(times) == report["cues"]:
            splits = place_cuts(times, speech, report["splits"], report["offsets"])
            offsets = [report["offsets"][bisect.bisect_right(splits, i)] for i in range(len(times))]
            joined = zip(times, offsets, strict=True)
            moved = retime(data, [(start + by, end + by) for (start, end), by in joined])
    return report, moved


def said_lines(data):
    return [
        (start, transcript.said(text))
        for (start, _), text in zip(cues(data), texts(data), strict=True)
    ]


def by_words(video, sub, data, state, server, others=()):
    """Compare a subtitle with a transcript when the speech alone settles nothing.

    Others are names and texts of subtitles that may hold the lines this video needs.
    Returns a status, the moved subtitle if there is one, and a description. A "loose" file has
    the right words at times that no repair puts right. It comes with the best text so far and
    the share of its lines that are in time.
    """
    times = cues(data)
    spans = speech_in(video, state)
    tag = (language(video, sub) or [""])[0].lower()
    if sub.suffix.lower() != ".srt" or not times or not spans or not tag:
        return "unsure", None, ""
    stream, spoken = transcript.track(video)
    if spoken != "und" and spoken not in transcript.LANGUAGES.get(tag, (tag,)):
        return "unsure", None, ""
    lines = said_lines(data)
    sound = transcript.listen(video, stream)
    # Every fourth stretch is enough to recognize the episode and a subtitle that is fine.
    heard = transcript.hear(server, sound, spans[::4], tag)
    if (count := sum(len(text) for _, text in heard)) < 150:
        heard = transcript.hear(server, sound, spans, tag)
        count = sum(len(text) for _, text in heard)
    share, anchors = transcript.compare(lines, heard)
    status = "wrong" if share < 0.15 and spoken != "und" and count >= 150 else "unsure"
    if transcript.overlap(lines, heard) < KNOWN:
        ranked = [(transcript.overlap(said_lines(t), heard), name, t) for name, t in others]
        known, source, data = max(ranked, default=(0, "", b""))
        if known < KNOWN:
            return status, None, ""
        if len(heard) < len(spans):
            heard = transcript.hear(server, sound, spans, tag)
        moved, _, detail = by_segments(server, sound, tag, spans, heard, data)
        if moved is None:
            return status, None, ""
        return "wrong", moved, f"right lines were in {source}, {detail}"

    enough = share >= 0.5 and len(anchors) >= 10
    if enough and transcript.near_share([move for _, move in anchors]) >= SURE:
        return "ok", None, ""
    if len(heard) < len(spans):
        heard = transcript.hear(server, sound, spans, tag)
        _, anchors = transcript.compare(lines, heard)
    if enough:
        before = transcript.near_share([move for _, move in anchors])
        if before >= SURE:
            return "ok", None, ""
        after, moved = transcript.follow(times, anchors)
        # A long jump back means that the lines before it belong to a segment that is missing.
        whole = all(
            later[0] > start - transcript.REACH for (start, _), later in pairwise(moved)
        )
        if whole and after >= SURE and after >= before + 0.1:
            moved = retime(data, moved)
            if not better(server, sound, tag, data, moved):
                return "unsure", None, ""
            detail = f"by transcript, lines in sync {before:.0%} to {after:.0%}"
            return "off", moved, detail
    moved, still, detail = by_segments(server, sound, tag, spans, heard, data)
    if still:
        return "ok", None, ""
    if moved is not None and not better(server, sound, tag, data, moved):
        moved, detail = None, ""
    if enough:
        best = data if moved is None else moved
        _, anchors = transcript.compare(said_lines(best), heard)
        share = transcript.near_share([move for _, move in anchors]) if anchors else 0
        if share < SURE and (moved is not None or shown(server, sound, tag, data) < SHOWN):
            return "loose", best, share
    if moved is not None:
        return "off", moved, detail
    return ("held" if detail else "unsure"), None, detail


def shown(server, sound, tag, data):
    lines = [(*t, text) for t, (_, text) in zip(cues(data), said_lines(data), strict=True)]
    return transcript.said_when_shown(server, sound, lines, tag)


def better(server, sound, tag, old, new):
    """Whether clearly more words are said while they are shown than before the move.

    Loose captions can look off by their anchors although every line is shown in time.
    """
    was, now = (shown(server, sound, tag, data) for data in (old, new))
    return now >= was + 0.05


def by_segments(server, sound, tag, spans, heard, data):
    """Move the segments of a subtitle to where they are said, and leave the others out.

    Only lines that the video has no room for are left out. Returns the new subtitle, whether
    its lines were in place already, and a description. There is no new subtitle unless the
    words are heard while they are shown. A description alone says why there is none.
    """
    times, lines = cues(data), said_lines(data)
    stretches = [(*span, text) for span, (_, text) in zip(spans, heard, strict=True)]
    placed = transcript.arrange(times, lines, stretches)
    shown = [(*placed[cue], lines[cue][1]) for cue in sorted(placed)]
    share, shift = transcript.on_time(server, sound, shown, tag)
    if share < 0.5:
        return None, False, ""
    length = len(sound) * 1000 // transcript.RATE
    added = transcript.fill(times, placed, length)
    if len(added) > GUESSED * len(times):
        shown = [(*added[cue], lines[cue][1]) for cue in sorted(added)]
        if transcript.said_when_shown(server, sound, shown, tag, shift) < 0.5:
            detail = f"no sure place for {len(added)} of {len(times)} lines, left as it is"
            return None, False, detail
    placed |= added
    placed = {
        cue: (start + shift, end + shift)
        for cue, (start, end) in placed.items()
        # A line shown mostly before the start is the last one of the segment before.
        if start + end + 2 * shift > 0 and start + shift < length
    }
    order = sorted(placed, key=placed.get)
    moved = retime(pick(data, order), [placed[cue] for cue in order])
    still = transcript.near_share([placed[cue][0] - times[cue][0] for cue in order]) >= SURE
    silent = sum(
        end - start
        for start, end, text in stretches
        if len(text) >= 3 and not any(s < end and e > start for s, e in placed.values())
    )
    detail = f"{len(order)} of {len(times)} lines fit, {share:.0%} of their words heard on time"
    if guessed := sum(cue in added for cue in order):
        detail += f", {guessed} placed by the lines around them"
    if len(order) < len(times):
        detail += f", {len(times) - len(order)} lines dropped"
    if silent >= 1000:
        detail += f", {silent // 1000} s of speech without a line"
    return moved, still, detail


def in_range(report, limit):
    return report["ratio"] == 1 and all(abs(offset) <= limit for offset in report["offsets"])


def in_sync(report, limit=CLOSE):
    return report["verdict"] == "solid" and in_range(report, limit)


def plausible(report):
    return report["sigma"] >= PLAUSIBLE_SIGMA and in_range(report, PLAUSIBLE_MS)


def describe(report):
    parts = ", ".join(f"{offset / 1000:+.2f} s" for offset in report["offsets"])
    drift = f", speed x{report['ratio']:.4f}" if report["ratio"] != 1 else ""
    return parts + drift


def language(video, sub):
    return sub.name[len(video.stem) :].split(".")[1:2]


def named_after(videos, sub):
    return next((v for v in videos if sub.name.startswith(v.stem + ".")), None)


def pairs(folder):
    """Every video in a folder, and every external subtitle with the video it is named after."""
    files = sorted(f for f in folder.iterdir() if f.is_file() and not f.name.startswith("."))
    videos = sorted((f for f in files if f.suffix.lower() in VIDEOS), key=lambda f: -len(f.stem))
    found = {}
    for sub in files:
        if sub.suffix.lower() in SUBTITLES and ".forced." not in sub.name.lower():
            if video := named_after(videos, sub):
                found[sub] = video
    return videos, found


class BazarrUnavailable(OSError):
    """Bazarr is down, refused the request or sent something unexpected."""

    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


@dataclass(frozen=True)
class Download:
    kind: str  # "episodes" or "movies", as in the addresses of the API
    ids: dict
    provider: str
    subs_id: str
    language: str
    path: str
    blacklisted: bool
    title: str  # of the episode, empty for a movie
    hi: bool  # for the hearing impaired


class Bazarr:
    def __init__(self, url, key):
        self.url = url.rstrip("/") + "/api/"
        self.key = key
        self.http = urllib.request.build_opener(NoRedirect)

    def api(self, endpoint, body=None, timeout=60, **params):
        request = urllib.request.Request(
            self.url + endpoint + "?" + urllib.parse.urlencode(params),
            headers={"X-API-KEY": self.key},
            data=None if body is None else urllib.parse.urlencode(body).encode(),
        )
        try:
            with self.http.open(request, timeout=timeout) as response:
                return json.loads(response.read() or b"null")
        except (OSError, HTTPException, ValueError) as error:
            code = getattr(error, "code", None)
            text = f"Bazarr {endpoint} failed: {code or type(error).__name__}"
            raise BazarrUnavailable(text, code) from None

    def rows(self, endpoint, timeout=60, **params):
        reply = self.api(endpoint, timeout=timeout, **params)
        rows = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise BazarrUnavailable(f"Bazarr {endpoint} sent an unexpected answer")
        return rows

    def working_on(self, sub):
        """Whether Bazarr has a job queued or running that names this file.

        A sync names its file from the moment it is queued. The history is no help here. It gets
        no entry when a sync is off, skipped or failed.
        """
        try:
            jobs = self.rows("system/jobs")
        except BazarrUnavailable as error:
            if error.code == 404:  # Bazarr 1.5.2 and older have no job list.
                return False
            raise
        return any(
            job.get("status") in ("pending", "running")
            # Bazarr 1.5.4 has the file in the progress message.
            and str(sub) in f"{job.get('job_name')} {job.get('progress_message')}"
            for job in jobs
        )

    def source(self, video, sub):
        """The download behind this file, if Bazarr has a record of it."""
        for series in self.rows("series"):
            if not video.is_relative_to(str(series.get("path") or "-")):
                continue
            number = series.get("sonarrSeriesId")
            for episode in self.rows("episodes", **{"seriesid[]": number}):
                if episode.get("path") == str(video):
                    ids = {"seriesid": number, "episodeid": episode.get("sonarrEpisodeId")}
                    title = str(episode.get("title") or "")
                    return self.last_download("episodes", ids, sub, title)
        for movie in self.rows("movies"):
            if movie.get("path") == str(video):
                return self.last_download("movies", {"radarrid": movie.get("radarrId")}, sub)
        return None

    def last_download(self, kind, ids, sub, title=""):
        if not all(isinstance(number, int) for number in ids.values()):
            raise BazarrUnavailable(f"Bazarr {kind} sent an unexpected answer")
        for entry in self.rows(kind + "/history", **ids):  # newest first
            if entry.get("subtitles_path") != str(sub):
                continue
            if entry.get("action") in (4, 6):  # uploaded by hand or translated
                return None
            if entry.get("subs_id") and entry.get("provider"):
                spoken = entry.get("language")
                return Download(
                    kind,
                    ids,
                    str(entry["provider"]),
                    str(entry["subs_id"]),
                    str(spoken.get("code2")) if isinstance(spoken, dict) else "",
                    str(sub),
                    entry.get("blacklisted") is True,
                    title,
                    isinstance(spoken, dict) and spoken.get("hi") is True,
                )
        return None

    def ready(self, provider):
        """False while a provider is paused, for example by its daily download limit."""
        states = {entry.get("name"): entry.get("status") for entry in self.rows("providers")}
        return states.get(provider, "Good") == "Good"

    def candidates(self, download, tag):
        """Search without downloading. The first one is the best guess for this episode."""

        def plain(text):
            text = re.sub("['’]", "", str(text).lower()).replace("_", " ")
            return " " + " ".join(re.findall(r"\w+", text)) + " "

        def rank(row):
            score = row.get("score")
            return (
                # A provider can number a season differently. Then only the title is right.
                title.strip() != "" and title not in plain(row.get("release_info")),
                -score if isinstance(score, int) else 0,
                (row.get("hearing_impaired") == "True") != download.hi,
            )

        found = self.rows("providers/" + download.kind, timeout=600, **download.ids)
        anything = "." + tag in SUBTITLES  # the file name has no language
        title = plain(download.title)
        fits = [
            row
            for row in found
            if row.get("forced") != "True"
            # Compare "pt" for "pt-BR". Bazarr writes regions in more than one way.
            and (anything or str(row.get("language")).lower()[:2] == tag[:2])
        ]
        return sorted(fits, key=rank)

    def fetch(self, download, candidate):
        """Download one candidate over the current file, whatever Bazarr's minimum score is."""
        fields = ("forced", "original_format", "provider", "subtitle")
        body = {**download.ids, "hi": candidate.get("hearing_impaired")}
        self.api(
            "providers/" + download.kind,
            {**body, **{name: candidate.get(name) for name in fields}},
            timeout=600,
        )

    def reject(self, download):
        """Blacklist a download. Bazarr deletes the file first and then looks for the next best."""
        body = {
            **download.ids,
            "provider": download.provider,
            "subs_id": download.subs_id,
            "language": download.language,
            "subtitles_path": download.path,
        }
        # Older versions answer only after the search.
        self.api(download.kind + "/blacklist", body, timeout=600)


class Checker:
    def __init__(self, state, fix, bazarr=None, whisper="", grace=0, since=0):
        self.state, self.fix, self.bazarr, self.grace = state, fix, bazarr, grace
        self.whisper, self.since = whisper, since
        self.seen = {}  # the stamps of the files as they were read
        self.db = sqlite3.connect(state / "subtitles.db", timeout=60)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS subtitles (path TEXT PRIMARY KEY, stamp TEXT,"
            " status TEXT, detail TEXT, downloads INTEGER DEFAULT 0, checked REAL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS loose (video TEXT, stamp TEXT, language TEXT,"
            " share REAL, repaired INTEGER, text BLOB)"
        )

    def stamp(self, *files):
        return "|".join(f"{f.stat().st_size}:{f.stat().st_mtime_ns}" for f in files)

    def row(self, sub):
        query = "SELECT stamp, status, checked, downloads, detail FROM subtitles WHERE path = ?"
        return self.db.execute(query, (str(sub),)).fetchone()

    def settled(self, video, sub):
        """Whether the file is still the one that was read and Bazarr is not about to write it."""
        if not sub.exists() or self.stamp(video, sub) != self.seen[sub]:
            print("subtitle changed during the check", json.dumps(sub.name), flush=True)
            return False
        if self.bazarr and self.bazarr.working_on(sub):
            print("subtitle left to Bazarr for now", json.dumps(sub.name), flush=True)
            return False
        return True

    def pending(self, video, sub):
        changed = max(video.stat().st_mtime, sub.stat().st_mtime)
        if time.time() - changed < self.grace:
            return False
        row = self.row(sub)
        if not row:
            return changed >= self.since
        if row[0] != self.stamp(video, sub):
            return True
        # A requested file that is still the same was put back, or no replacement came.
        if row[1] in ("waiting", "requested"):
            return self.fix and time.time() - row[2] > (RETRY if row[1] == "waiting" else ARRIVAL)
        # Findings from check mode, or from before Bazarr was connected, are open work now.
        return self.fix and (
            row[1] in ("off", "wrong") or (row[1] == "unmatched" and self.bazarr is not None)
        )

    def record(self, video, sub, status, detail="", downloads=0):
        # A file that Bazarr replaced during the check keeps the old stamp and is checked again.
        mark = self.seen.get(sub) or self.stamp(video, sub)
        with self.db:
            self.db.execute(
                "INSERT INTO subtitles VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET"
                " stamp = excluded.stamp, status = excluded.status, detail = excluded.detail,"
                " downloads = downloads + excluded.downloads, checked = excluded.checked",
                (str(sub), mark, status, detail, downloads, time.time()),
            )
            if status == "ok":
                key = str(video), *language(video, sub)
                self.db.execute("DELETE FROM loose WHERE video = ? AND language = ?", key)
        if status != "ok":
            print("subtitle", status, json.dumps(sub.name), detail, flush=True)

    def backup(self, sub):
        return self.state / "replaced" / sub.relative_to(sub.anchor)

    def replace(self, sub, data):
        self.keep(sub)
        partial = sub.with_name(f".{sub.name}.partial")
        try:
            partial.write_bytes(data)
            shutil.copymode(sub, partial)
            partial.replace(sub)
        finally:
            partial.unlink(missing_ok=True)
        self.seen.pop(sub, None)

    def keep(self, sub):
        backup = self.backup(sub)
        # The first copy is the original. Later repairs must not overwrite it.
        if not backup.exists():
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sub, backup)

    def set_aside(self, sub):
        """Keep an outdated original under another name, where Undo does not find it."""
        backup = self.backup(sub)
        backup.replace(backup.with_name(f"{backup.name}.{time.time_ns()}"))

    def folder(self, folder):
        videos, found = pairs(folder)
        self.seen = {sub: self.stamp(video, sub) for sub, video in found.items()}
        waiting = [
            sub
            for sub, video in found.items()
            if self.pending(video, sub) and self.settled(video, sub)
        ]
        if not waiting:
            return
        # Read everything first. One wrong file can hold the text another episode needs.
        contents = {sub: sub.read_bytes() for sub in found}
        doubtful = []
        for sub in waiting:
            video = found[sub]
            backup, row = self.backup(sub), self.row(sub)
            # With the same stamp it was Splicarr that left or put the original there.
            if backup.exists() and not (row and row[0] == self.seen[sub]):
                if backup.read_bytes() == contents[sub]:
                    self.record(video, sub, "restored", "original put back by hand, left alone")
                    continue
                file = self.seen[sub].split("|")[1]
                if row and row[1] != "requested" and row[0].split("|")[-1] != file:
                    # An upgrade, for example. Undo must not bring back what it replaced.
                    self.set_aside(sub)
            try:
                report, moved = measure(video, sub.name, contents[sub], self.state)
            except (Unreadable, subprocess.TimeoutExpired) as error:
                self.record(video, sub, "failed", str(error)[-200:])
                continue
            if in_sync(report):
                self.record(video, sub, "ok")
            elif moved is not None:
                self.repair(video, sub, moved, describe(report))
            elif (
                self.whisper
                and (status := self.ask_whisper(video, sub, found, contents)) != "unsure"
            ):
                if status == "wrong":
                    # The transcript was compared with the whole folder already.
                    detail = "another episode, and no subtitle in this folder has the words"
                    self.download(video, sub, detail)
            elif plausible(report):
                detail = f"seems right, speech too unclear to move it by {describe(report)}"
                self.record(video, sub, "unsure", detail)
            else:
                doubtful.append(sub)
        owners = {sub: self.owner(found[sub], sub, contents[sub], videos) for sub in doubtful}
        for sub, owner in owners.items():
            video = found[sub]
            if owner is None:
                self.record(video, sub, "suspect", "no clear match here or with another video")
                continue
            detail = f"belongs to {owner.stem}"
            donor = self.donor(video, sub, found, contents, owners)
            if donor:
                text, name = donor
                self.repair(video, sub, text, f"{detail}, right one was in {name}", "wrong")
            else:
                self.download(video, sub, detail)

    def ask_whisper(self, video, sub, found, contents):
        """Settle a file by its words. Only "wrong" and "unsure" leave work for the caller."""
        others = [
            (other.name, text)
            for other in contents
            if other.suffix == sub.suffix
            and other != sub
            and language(found[other], other) == language(video, sub)
            # A repaired file may have held lines that another video still needs.
            for text in {contents[other], self.original(other)}
        ]
        try:
            status, moved, detail = by_words(
                video, sub, contents[sub], self.state, self.whisper, others
            )
        except (subprocess.SubprocessError, LookupError) as error:
            print("transcript failed", json.dumps(sub.name), type(error).__name__, flush=True)
            return "unsure"
        if moved is None and status in ("wrong", "unsure"):
            return status
        if status == "loose":
            self.loose(video, sub, contents[sub], moved, detail)
            return "settled"
        if moved is not None and self.fix:
            if not self.settled(video, sub):
                return "settled"
            self.replace(sub, moved)
            status = "fixed"
        self.record(video, sub, status, detail)
        return "settled"

    def loose(self, video, sub, data, best, share):
        """Ask for another download, and remember this one in case none is better."""
        if self.fix:
            mark = self.stamp(video)
            with self.db:
                # Candidates for an older release of the video say nothing about this one.
                self.db.execute(
                    "DELETE FROM loose WHERE video = ? AND stamp != ?", (str(video), mark)
                )
                self.db.execute(
                    "INSERT INTO loose VALUES (?, ?, ?, ?, ?, ?)",
                    (str(video), mark, *language(video, sub), share, best != data, best),
                )
        detail = f"right words, but at best {share:.0%} of the lines in time"
        self.download(video, sub, detail, "off")

    def give_up(self, video, sub, status, detail):
        """Nothing else to try. Keep the closest of the loose files, if there were any."""
        found = self.db.execute(
            "SELECT share, repaired, text FROM loose WHERE video = ? AND stamp = ? AND language = ?"
            " ORDER BY share DESC, repaired LIMIT 1",
            (str(video), self.stamp(video), *language(video, sub)),
        ).fetchone()
        if not found:
            self.record(video, sub, status, detail)
        elif self.settled(video, sub):
            share, repaired, text = found
            if sub.read_bytes() != text:
                self.replace(sub, text)
            detail += f", kept the closest one with {share:.0%} of its lines in time"
            self.record(video, sub, "fixed" if repaired else "held", detail)

    def original(self, sub):
        backup = self.backup(sub)
        return backup.read_bytes() if backup.exists() else b""

    def fit(self, video, name, data):
        """The moved subtitle when it clearly belongs to this video."""
        if measure(video, name, data, self.state, quick=True)[0]["sigma"] < PLAUSIBLE_SIGMA:
            return None
        return measure(video, name, data, self.state)[1]

    def owner(self, video, sub, data, videos):
        """The other video in the folder whose sound this subtitle clearly fits."""
        for other in sorted(videos):
            if other == video:
                continue
            try:
                if self.fit(other, sub.name, data) is not None:
                    return other
            except (Unreadable, subprocess.TimeoutExpired):
                continue
        return None

    def donor(self, video, sub, found, contents, owners):
        for other, text in contents.items():
            if (
                other == sub
                or other.suffix != sub.suffix
                or language(found[other], other) != language(video, sub)
                or found[other] == video
                or owners.get(other, video) != video
            ):
                continue
            moved = self.fit(video, other.name, text)
            if moved is not None:
                return moved, other.name
        return None

    def repair(self, video, sub, data, detail, finding="off"):
        after = measure(video, sub.name, data, self.state)[0]
        if not in_sync(after, SETTLED):
            self.record(video, sub, "held", detail + ", but the result did not check out")
        elif self.fix:
            if self.settled(video, sub):
                self.replace(sub, data)
                self.record(video, sub, "fixed", detail)
        else:
            self.record(video, sub, finding, detail)

    def download(self, video, sub, detail, finding="wrong"):
        row = self.row(sub)
        if row and row[0] == self.seen[sub] and PUT_BACK in row[4]:
            detail += PUT_BACK
        if not self.fix:
            self.record(video, sub, finding, detail)
        elif not self.bazarr:
            self.give_up(video, sub, "unmatched", detail)
        elif row and row[3] >= DOWNLOADS:
            self.give_up(video, sub, "held", f"{detail}, {DOWNLOADS} downloads did not fit")
        else:
            try:
                self.request(video, sub, detail)
            except BazarrUnavailable as error:
                self.record(video, sub, "waiting", f"{detail}, {error}")

    def request(self, video, sub, detail):
        """Have Bazarr replace a file. Nothing is deleted unless it lists another one."""
        if not (source := self.bazarr.source(video, sub)):
            self.give_up(video, sub, "held", f"{detail}, Bazarr has no record of this file")
            return
        if not self.bazarr.ready(source.provider):
            self.record(video, sub, "waiting", f"{detail}, {source.provider} is paused")
            return
        found = self.bazarr.candidates(source, language(video, sub)[0].lower())
        # The list still has the current file until that is blacklisted.
        if len(found) <= (not source.blacklisted):
            self.give_up(video, sub, "waiting", f"{detail}, Bazarr finds no other subtitle yet")
            return
        if not self.settled(video, sub):
            return
        self.keep(sub)
        # Recorded first. After a crash or a lost answer put_back() still knows the file.
        self.record(video, sub, "requested", detail, 1)
        try:
            if source.blacklisted:
                # Rejected before, and Bazarr's own search brought nothing.
                self.bazarr.fetch(source, found[0])
            else:
                self.bazarr.reject(source)
        except BazarrUnavailable as error:
            if sub.exists():
                self.record(video, sub, "waiting", f"{detail}, {error}", -1)

    def put_back(self):
        """Return the original of every file that Bazarr deleted and did not replace in time.

        When the replacement comes later under another name, take the original away again.
        """
        if not self.fix:
            return
        rows = self.db.execute(
            "SELECT path, stamp, detail, checked FROM subtitles WHERE status = 'requested'"
        ).fetchall()
        for name, mark, detail, asked in rows:
            sub = Path(name)
            if not sub.parent.is_dir() or not self.backup(sub).exists():
                continue
            back = sub.exists()
            if (PUT_BACK not in detail) if back else (time.time() - asked < ARRIVAL):
                continue
            if self.bazarr and self.bazarr.working_on(sub):
                continue
            try:
                with alone(self.state, sub.parent):
                    if back:
                        self.remove_returned(sub, mark, asked)
                    else:
                        self.return_original(sub, detail)
            except OSError as error:
                print("subtitle not put back", json.dumps(sub.name), error, flush=True)

    def close(self, sub):
        self.set_aside(sub)
        with self.db:
            self.db.execute("DELETE FROM subtitles WHERE path = ?", (str(sub),))

    def remove_returned(self, sub, mark, asked):
        """Remove a wrong file that was put back, once its replacement has another name."""
        found = pairs(sub.parent)[1]
        if not (video := found.get(sub)) or self.stamp(video, sub) != mark:
            return
        if sub.read_bytes() == self.original(sub) and any(
            owner == video
            and other != sub
            and language(video, other) == language(video, sub)
            and other.stat().st_mtime > asked
            for other, owner in found.items()
        ):
            sub.unlink()
            self.close(sub)
            print("subtitle replaced under another name", json.dumps(sub.name), flush=True)

    def return_original(self, sub, detail):
        videos, found = pairs(sub.parent)
        video = named_after(videos, sub)
        if not video or any(
            owner == video and language(video, other) == language(video, sub)
            for other, owner in found.items()
        ):
            # The video is gone, or the replacement has another name such as .hi.srt.
            self.close(sub)
            return
        partial = sub.with_name(f".{sub.name}.partial")
        try:
            shutil.copy(self.backup(sub), partial)
            partial.replace(sub)
        finally:
            partial.unlink(missing_ok=True)
        self.seen.pop(sub, None)
        # Still open. The next try picks a candidate itself.
        self.record(video, sub, "requested", detail + PUT_BACK)


def checker(cfg, state, grace=0, since=0):
    bazarr = None
    if cfg.bazarr_url:
        bazarr = Bazarr(cfg.bazarr_url, cfg.bazarr_key_file.read_text().strip())
    return Checker(state, cfg.fix, bazarr, cfg.whisper_url, grace, since)


@contextmanager
def alone(state, folder, flags=fcntl.LOCK_EX):
    """Keep a check and an undo out of the same folder."""
    # shortcut: one empty file stays per folder, prune if that adds up.
    file = state / "locks" / hashlib.sha256(str(folder).encode()).hexdigest()[:32]
    file.parent.mkdir(exist_ok=True)
    with file.open("a") as lock:
        fcntl.flock(lock, flags)
        yield


def scan(work, folders):
    """Check folders one at a time. Yields whether each one could be processed."""
    for folder in folders:
        try:
            with (work.state / "subtitles.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with alone(work.state, folder):
                    work.folder(folder)
            yield True
        except Exception as error:  # noqa: BLE001 - one bad folder must not stop the others
            print("subtitle check failed", json.dumps(str(folder)), type(error).__name__, error)
            yield False


def folders(library):
    """Newest first, so a fresh download never waits behind the rest of the library."""
    found = {}
    for root in library:
        for name, _, files in os.walk(root):
            stamps = [
                path.stat().st_mtime
                for path in (Path(name) / file for file in files)
                if path.suffix.lower() in SUBTITLES and path.is_file()
            ]
            if stamps:
                found[Path(name)] = max(stamps)
    return sorted(found, key=found.get, reverse=True)


def watch(cfg, state):
    while True:
        started = time.monotonic()
        try:
            work = checker(cfg, state, grace=120, since=cfg.since)
            if work.bazarr:
                work.bazarr.rows("providers")  # no round while Bazarr is down or restarting
            work.put_back()
            for _ in scan(work, folders(cfg.library)):
                if time.monotonic() - started > RESCAN:
                    break
            else:
                time.sleep(RESCAN)
        except (OSError, sqlite3.Error) as error:
            print("subtitle scan failed", type(error).__name__, flush=True)
            time.sleep(RESCAN)


def results(cfg, state):
    """What the web interface shows. Fine files are only counted, a library can hold thousands."""
    found = {"on": cfg is not None, "ok": 0, "files": []}
    file = state / "subtitles.db"
    if not file.exists():
        return found
    writable = [
        root
        for root in (cfg.library if cfg and cfg.fix else ())
        if not os.statvfs(root).f_flag & os.ST_RDONLY
    ]
    with closing(sqlite3.connect(file)) as db:
        rows = db.execute(
            "SELECT path, stamp, status, detail, downloads, checked FROM subtitles"
            " WHERE status != 'ok'"
        )
        for name, mark, status, detail, downloads, checked in rows:
            found["files"].append(
                {
                    "path": name,
                    "revision": mark,
                    "status": status,
                    "detail": detail,
                    "checked": checked,
                    # After a download the kept original is the file that was judged wrong.
                    "undo": status == "fixed"
                    and not downloads
                    and any(Path(name).is_relative_to(root) for root in writable),
                }
            )
        query = "SELECT count(*) FROM subtitles WHERE status = 'ok'"
        found["ok"] = db.execute(query).fetchone()[0]
    return found


def undo(cfg, state, name, revision):
    """Put the original of a repaired file back. The next checks leave it alone."""
    row = next(
        (
            f
            for f in results(cfg, state)["files"]
            if f["undo"] and f["path"] == name and f["revision"] == revision
        ),
        None,
    )
    if not row:
        raise ValueError("This repair cannot be undone any more. Refresh to check its status.")
    sub = Path(row["path"])
    work = Checker(state, cfg.fix)
    try:
        with closing(work.db), alone(state, sub.parent, fcntl.LOCK_EX | fcntl.LOCK_NB):
            video = pairs(sub.parent)[1].get(sub) if sub.exists() else None
            if not video:
                raise ValueError("The subtitle or its video is gone. Nothing was changed.")
            if work.stamp(video, sub) != revision:
                raise ValueError("The file changed after the repair. Nothing was changed.")
            if not work.backup(sub).exists():
                raise ValueError("The original of this file was not kept. Nothing was changed.")
            work.replace(sub, work.original(sub))
            work.record(video, sub, "restored", "original put back, left alone")
    except BlockingIOError:
        raise ValueError("Splicarr is checking this folder now. Try again later.") from None
    except OSError:
        raise ValueError("Could not write the file. Check permissions and free space.") from None


def report(state):
    file = state / "subtitles.db"
    if not file.exists():
        print("No subtitles checked yet")
        return
    with closing(sqlite3.connect(file)) as db:
        for status, count in db.execute("SELECT status, count(*) FROM subtitles GROUP BY status"):
            print(count, status)
        rows = db.execute(
            "SELECT status, path, detail FROM subtitles WHERE status != 'ok' ORDER BY status, path"
        )
        for status, name, detail in rows:
            print(status, json.dumps(name), detail)
