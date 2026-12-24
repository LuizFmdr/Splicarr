"""Run media tools against trusted paths and validate their output."""

import itertools
import json
import os
import shutil
import struct
import subprocess
import time
from collections import Counter, defaultdict

from .disc import (
    SECTOR,
    Review,
    check_source,
    image_of,
    is_dvd,
    is_navigation,
    length,
    packets,
    parse,
    read_title,
    require,
    title_number,
    title_reader,
)

# FFmpeg's parser can give an audio frame the time of the next one. Put it back in line.
IN_LINE = "if(lte(abs(TS-PREV_OUTPTS-DURATION),1.5*DURATION),PREV_OUTPTS+DURATION,TS)"
SECOND = 90000  # DVD clock ticks. The copied video starts at one second, not at zero.
FRAME = 3003
# FFmpeg does not find these codes: the end of its table is cut off, and it lacks the old ones.
UNNAMED = {"iw": "heb", "in": "ind", "ji": "yid", "yo": "yor", "zh": "chi", "zu": "zul"}


def run(args, heartbeat, timeout=7200):
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        start = time.monotonic()
        while True:
            try:
                text, _ = proc.communicate(timeout=30)
                break
            except subprocess.TimeoutExpired:
                heartbeat()
                if time.monotonic() - start > timeout:
                    proc.kill()
                    proc.communicate()
                    raise Review("media tool timeout") from None
    # mkvmerge exits 1 when it finished with warnings. Callers validate the result.
    if proc.returncode and not (args[0] == "mkvmerge" and proc.returncode == 1):
        detail = " ".join(messages(text, "Error"))
        raise Review(f"{args[0]} exit {proc.returncode} {detail}".strip())
    return text


def messages(output, kind):
    lines = output.decode(errors="replace").splitlines()
    return [line[:300] for line in lines if line.startswith(kind)][:5]


def identify(path, heartbeat):
    obj = json.loads(run(["mkvmerge", "-J", str(path)], heartbeat, 240))
    require(not obj.get("errors") and obj.get("tracks"), "could not identify tracks")
    return obj


def identify_dvd(playlist, heartbeat):
    """Describe a DVD title like mkvmerge does. Skip streams the disc declares but lacks."""
    command = ["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_data"]
    # FFmpeg skips opening cells under a second unless told otherwise.
    command += ["-count_packets", "-f", "dvdvideo", "-trim", "0"]
    disc = playlist.parent
    command += ["-title", str(title_number(playlist)), "-i", str(image_of(disc) or disc)]
    streams = json.loads(run(command, heartbeat))["streams"]
    title = read_title(playlist)

    def language(s):
        code = title.languages.get(int(s["id"], 16))
        return s.get("tags", {}).get("language") or UNNAMED.get(code, "und")

    return {
        "tracks": [
            {
                "id": s["index"],
                "type": "subtitles" if s["codec_type"] == "subtitle" else s["codec_type"],
                "codec": s["codec_name"],
                "properties": {
                    "language": language(s),
                    "audio_channels": s.get("channels"),
                    "pixel_dimensions": f"{s.get('width')}x{s.get('height')}",
                    "stream_id": int(s["id"], 16),
                    # A hex dump. For subtitles it holds the colors.
                    "private": bytes.fromhex(
                        "".join(line[10:50] for line in s.get("extradata", "").splitlines())
                    ),
                },
            }
            for s in streams
            if int(s.get("nb_read_packets", 0))
        ],
        "chapters": [{"num_entries": sum(c.chapter for c in title.cells)}],
    }


def shift_time(data, at, offset):
    """Move a 33-bit time, stored as 3 + 15 + 15 bits with a marker bit after each part."""
    a, b, c = struct.unpack_from(">BHH", data, at)
    value = ((a >> 1 & 7) << 30 | b >> 1 << 15 | c >> 1) + offset
    a = a & 0xF1 | (value >> 30 & 7) << 1
    struct.pack_into(">BHH", data, at, a, value >> 14 & 0xFFFE | 1, value << 1 & 0xFFFE | 1)
    return value


def sectors(read, cell, heartbeat):
    for start in range(cell.first, cell.last + 1, 4096):
        heartbeat()
        data = bytearray(read(start, min(4096, cell.last + 1 - start)))
        for at in range(0, len(data), SECTOR):
            yield data, at


def copy_title(playlist, output, heartbeat):
    """Copy the video and audio of a DVD title to one file with one timeline.

    Return the clock at the start, at every other chapter and at the end, and for each
    subtitle stream its (clock, position) list and data.
    """
    title = read_title(playlist)
    read, _ = title_reader(playlist, title.title_set)
    marks, subtitles = [], defaultdict(lambda: ([], bytearray()))
    offset, begin, end, latest = 0, SECOND, SECOND, 0
    with output.open("xb") as stream:
        for cell in title.cells:
            unit = None
            for data, at in sectors(read, cell, heartbeat):
                found = list(packets(data, at))
                if is_navigation(data, at):
                    is_first, unit = unit is None, struct.unpack_from(">II", data, at + 0x39)
                    if is_first:
                        if cell.restarts or abs(unit[0] + offset - end) > SECOND / 2:
                            offset = end - unit[0]
                        opening = unit[0] + offset
                        if cell.chapter:
                            marks.append(opening)
                    continue
                write = stream.write
                for kind, place in found:
                    shown = None
                    if data[place + 7] & 0x80:
                        shown = shift_time(data, place + 9, offset)
                        begin = min(begin, shown)
                    if data[place + 7] & 0x40:
                        shift_time(data, place + 14, offset)
                    if kind == 0xE0:
                        latest = max(latest, shown or 0)
                    substream = data[place + 9 + data[place + 8]]
                    if kind == 0xBD and 0x20 <= substream < 0x40:
                        cues, images = subtitles[substream]
                        require(len(images) <= 64_000_000, "oversized subtitles")
                        if shown is not None:
                            cues.append((shown, len(images)))
                        write = images.extend
                write(data[at : at + SECTOR])
            # Film discs can state a unit up to a fifth too short, because they ignore repeated
            # fields. The last picture shows the real end, but not every picture has a time.
            # Take the end in the index if it is later by no more than such a unit can lack.
            stated = offset + unit[1]
            end = max(stated, latest + FRAME)
            listed = opening + cell.ticks * 2
            if end + FRAME // 2 < listed <= stated + (unit[1] - unit[0]) // 4 + FRAME:
                end = listed
    return [begin, *marks[1:], end], subtitles


def write_details(folder, info, marks, subtitles):
    """Write what the plain MPEG reader does not know as files that FFmpeg can read."""
    lines = [";FFMETADATA1"]
    for begin, end in itertools.pairwise(mark - marks[0] for mark in marks):
        lines += ["[CHAPTER]", "TIMEBASE=1/90000", f"START={begin}", f"END={end}"]
    (folder / "chapters.txt").write_text("\n".join(lines))

    video = next(t["properties"] for t in info["tracks"] if t["type"] == "video")
    tracks = [t["properties"] for t in info["tracks"] if t["type"] == "subtitles"]
    lines = [f"size: {video['pixel_dimensions']}"]
    lines += [track["private"].decode().strip() for track in tracks[:1]]
    # VobSub needs the sectors of one subtitle together. A disc mixes the languages.
    with (folder / "title.sub").open("xb") as stream:
        for track in tracks:
            cues, images = subtitles[track["stream_id"]]
            lines.append(f"id: {track['language']}, index: {track['stream_id'] & 31}")
            for shown, at in cues:
                when = (shown - marks[0]) // 90
                clock = f"{when // 3600000:02}:{when // 60000 % 60:02}:{when // 1000 % 60:02}"
                lines.append(
                    f"timestamp: {clock}:{when % 1000:03}, filepos: {stream.tell() + at:09x}"
                )
            stream.write(images)
    (folder / "title.idx").write_text("\n".join(lines))


def dvd_command(folder, partial, info, begin):
    """Build the MKV from the copied title.

    FFmpeg's DVD reader drops an AC-3 frame every few seconds. Its plain MPEG reader does not.
    """
    command = ["ffmpeg", "-nostdin", "-v", "error"]
    # FFmpeg would take a long silence for a clock jump and move the whole file. Not every
    # disc gives each picture a time. Some tracks start late, so look further than 5 MB.
    command += ["-copyts", "-itsoffset", f"{-begin / SECOND:.6f}", "-fflags", "+genpts"]
    command += ["-probesize", "200M", "-analyzeduration", "1G"]
    command += ["-f", "mpeg", "-i", str(folder / "title.vob")]
    command += ["-f", "ffmetadata", "-i", str(folder / "chapters.txt")]
    subtitles = [t for t in info["tracks"] if t["type"] == "subtitles"]
    if subtitles:
        command += ["-f", "vobsub", "-i", str(folder / "title.idx")]
    command += ["-map_chapters", "1", "-c", "copy"]
    for n, track in enumerate(info["tracks"]):
        command += [f"-metadata:s:{n}", f"language={track['properties']['language']}"]
        if track["type"] == "subtitles":
            command += ["-map", f"2:{subtitles.index(track)}"]
            continue
        command += ["-map", f"0:i:{track['properties']['stream_id']:#x}"]
        if track["codec"] == "pcm_dvd":
            # Matroska cannot hold DVD LPCM. FLAC keeps every sample.
            command += [f"-c:{n}", "flac"]
        elif track["type"] == "audio":
            command += [f"-bsf:{n}", f"setts=ts='{IN_LINE}'"]
    return [*command, "-f", "matroska", str(partial)]


def tracks(info):
    return Counter(
        (t["type"], t["properties"].get("language", "und"), t["properties"].get("audio_channels"))
        for t in info["tracks"]
        if t["type"] in {"video", "audio", "subtitles"}
    )


def layout(info):
    """Describe the tracks in order, with everything that has to agree before parts are joined."""
    names = (
        "language",
        "audio_channels",
        "audio_sampling_frequency",
        "audio_bits_per_sample",
        "pixel_dimensions",
        "display_dimensions",
    )
    return [
        (t["id"], t["type"], t["codec"], *(t["properties"].get(name) for name in names))
        for t in info["tracks"]
    ]


def clip_setups(playlist, heartbeat):
    """Describe the tracks and decoder settings of every clip. An MKV keeps those of the first."""
    command = ["ffprobe", "-v", "error", "-of", "json", "-show_data_hash", "md5"]
    command += ["-show_entries", "stream=codec_name,codec_type,channel_layout,extradata_hash"]
    found = set()
    for clip in {clip for clip, _, _ in parse(playlist)}:
        file = playlist.parents[1] / "STREAM" / (clip + ".m2ts")
        streams = json.loads(run([*command, str(file)], heartbeat, 240))["streams"]
        video = [s for s in streams if s["codec_type"] == "video"]
        require(video and "extradata_hash" in video[0], "could not read the video settings")
        found.add(json.dumps([layout(identify(file, heartbeat)), streams], sort_keys=True))
    return found


def inspect(playlist, heartbeat, more=()):
    """Check a playlist and describe its tracks. More playlists continue it on other discs."""
    size = check_source(playlist)
    dvd = is_dvd(playlist)
    info = identify_dvd(playlist, heartbeat) if dvd else identify(playlist, heartbeat)
    # TrueHD on Blu-ray carries a second AC-3 compatibility stream.
    ids = {t["id"] for t in info["tracks"] if t["codec"] == "TrueHD"}
    info["tracks"] = [
        t
        for t in info["tracks"]
        if not (
            t["codec"] == "AC-3" and ids.intersection(t["properties"].get("multiplexed_tracks", []))
        )
    ]
    video = [t for t in info["tracks"] if t["type"] == "video"]
    require(len(video) == 1, "missing or multiple video streams")
    require(any(t["type"] == "audio" for t in info["tracks"]), "no audio")
    height = int(video[0]["properties"]["pixel_dimensions"].split("x")[1])
    require(height in ((480, 576) if dvd else (1080, 2160)), f"unmapped resolution {height}")
    if more:
        # mkvmerge joins tracks by position and does not complain when they differ.
        others = [inspect(part, heartbeat) for part in more]
        same = all(layout(other) == layout(info) for _, other, _ in others)
        require(same, "the tracks of the discs differ")
        setups = set().union(*(clip_setups(part, heartbeat) for part in (playlist, *more)))
        require(len(setups) == 1, "the tracks or video settings of the clips differ")
        size += sum(part for part, _, _ in others)
        info["chapters"] = [
            {"num_entries": sum(ch["num_entries"] for ch in part.get("chapters", []))}
            for part in (info, *(other for _, other, _ in others))
        ]
    # A DVD title is copied to staging before it becomes an MKV.
    return size * 2 if dvd else size, info, height


def convert(playlist, output, info, heartbeat, more=()):
    partial = output.with_suffix(".partial")
    require(not partial.is_symlink() and not output.is_symlink(), "unsafe staging path")
    require(not output.exists(), "staged file already exists, inspect before retry")
    require(not partial.exists(), "partial file already exists, inspect before retry")
    scratch = output.with_suffix(".dvd")
    require(not os.path.lexists(scratch), "partial file already exists, inspect before retry")
    audio = ",".join(str(t["id"]) for t in info["tracks"] if t["type"] == "audio")
    command = ["mkvmerge", "--quiet", "-o", str(partial), "--audio-tracks", audio, str(playlist)]
    for part in more:
        command += ["--audio-tracks", audio, f"+{part}"]
    try:
        if is_dvd(playlist):
            scratch.mkdir()
            marks, subtitles = copy_title(playlist, scratch / "title.vob", heartbeat)
            write_details(scratch, info, marks, subtitles)
            command = dvd_command(scratch, partial, info, marks[0])
        text = run(command, heartbeat)
        validate(playlist, partial, info, heartbeat, more)
        # Flush the validated file before publishing its final name.
        with partial.open("rb") as stream:
            os.fsync(stream.fileno())
        partial.rename(output)
    finally:
        partial.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)
    return messages(text, "Warning")


def validate(playlist, path, info, heartbeat, more=()):
    result = identify(path, heartbeat)
    require(tracks(info) == tracks(result), "track count, language or channel mismatch")
    expected = sum(ch["num_entries"] for ch in info.get("chapters", []))
    require(
        sum(ch["num_entries"] for ch in result.get("chapters", [])) >= expected, "lost chapters"
    )
    probe = json.loads(
        run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            heartbeat,
            240,
        )
    )
    lengths = [length(parse(part)) for part in (playlist, *more)]
    require(abs(float(probe["format"]["duration"]) - sum(lengths)) < 2, "runtime mismatch")
    for n, at in enumerate(itertools.accumulate(lengths[:-1]), 1):
        check_join(path, at, result, info["chapters"][n:], heartbeat)


def check_join(path, at, result, chapters, heartbeat):
    """Check that chapters, picture and sound go on where the next disc starts."""
    command = ["ffprobe", "-v", "error", "-of", "json", "-show_chapters", "-show_entries"]
    command += ["packet=stream_index,pts_time", "-read_intervals", f"{at - 5:.3f}%{at + 5:.3f}"]
    found = json.loads(run([*command, str(path)], heartbeat, 240))
    later = sum(float(chapter["start_time"]) > at - 2 for chapter in found["chapters"])
    require(later >= sum(ch["num_entries"] for ch in chapters), "misplaced chapters")
    for n, track in enumerate(result["tracks"]):
        if track["type"] in ("video", "audio"):
            times = [float(p["pts_time"]) for p in found["packets"] if p["stream_index"] == n]
            times = sorted([at - 5, *(t for t in times if abs(t - at) < 5), at + 5])
            gap = max(b - a for a, b in itertools.pairwise(times))
            require(gap < 1, "gap in the picture or sound between two discs")
