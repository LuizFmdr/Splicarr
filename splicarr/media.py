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
    check_sector,
    check_source,
    is_dvd,
    is_navigation,
    length,
    parse,
    read_title,
    require,
    title_number,
    title_reader,
)

# FFmpeg's parser can give an audio frame the time of the next one. Put it back in line.
IN_LINE = "if(lte(abs(TS-PREV_OUTPTS-DURATION),1.5*DURATION),PREV_OUTPTS+DURATION,TS)"
SECOND = 90000  # DVD clock ticks. A copied title starts at one second, not at zero.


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
    command += ["-title", str(title_number(playlist)), "-i", str(playlist.parent)]
    streams = json.loads(run(command, heartbeat))["streams"]
    return {
        "tracks": [
            {
                "id": s["index"],
                "type": "subtitles" if s["codec_type"] == "subtitle" else s["codec_type"],
                "codec": s["codec_name"],
                "properties": {
                    "language": s.get("tags", {}).get("language", "und"),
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
        "chapters": [{"num_entries": sum(c.chapter for c in read_title(playlist).cells)}],
    }


def shift_timestamp(data, at, offset):
    """Move a 33-bit time, stored as 3 + 15 + 15 bits with a marker bit after each part."""
    a, b, c = struct.unpack_from(">BHH", data, at)
    value = ((a >> 1 & 7) << 30 | b >> 1 << 15 | c >> 1) + offset
    a = a & 0xF1 | (value >> 30 & 7) << 1
    struct.pack_into(">BHH", data, at, a, value >> 14 & 0xFFFE | 1, value << 1 & 0xFFFE | 1)
    return value


def shift_sector(data, at, offset):
    """Move every time in a DVD sector. Return the first presentation time, if there is one."""
    limit, at, shown = at + SECTOR, at + 14, None
    while at + 19 <= limit and data[at : at + 3] == b"\0\0\1":
        if data[at + 3] == 0xBD or 0xC0 <= data[at + 3] <= 0xEF:
            if data[at + 7] & 0x80:
                time = shift_timestamp(data, at + 9, offset)
                shown = time if shown is None else shown
            if data[at + 7] & 0x40:
                shift_timestamp(data, at + 14, offset)
        at += 6 + int.from_bytes(data[at + 4 : at + 6], "big")
    return shown


def copy_title(playlist, output, heartbeat):
    """Copy the video and audio of a DVD title to one file with one timeline.

    Return the chapter starts with the end of the title, and each subtitle stream as its
    (milliseconds, position) list and data.
    """
    title = read_title(playlist)
    read, _ = title_reader(playlist, title.title_set)
    chapters, subtitles = [], defaultdict(lambda: ([], bytearray()))
    offset, end, real, stated = 0, SECOND, 1, 1
    with output.open("xb") as stream:
        for cell in title.cells:
            begin = until = None
            for start in range(cell.first, cell.last + 1, 4096):
                heartbeat()
                data = bytearray(read(start, min(4096, cell.last + 1 - start)))
                for at in range(0, len(data), SECTOR):
                    check_sector(data, at)
                    if is_navigation(data, at):
                        now, ends = struct.unpack_from(">II", data, at + 0x39)
                        if begin is None:
                            if cell.restarts or abs(now + offset - end) > SECOND / 2:
                                offset = end - now
                            if cell.chapter:
                                chapters.append(now + offset - SECOND)
                        else:
                            real += now - begin
                            stated += until - begin
                        begin, until = now, ends
                        continue
                    shown = shift_sector(data, at, offset)
                    sector = data[at : at + SECTOR]
                    substream = sector[0x17 + sector[0x16]]
                    if sector[0x11] == 0xBD and 0x20 <= substream < 0x40:
                        cues, images = subtitles[substream]
                        if shown is not None:
                            cues.append((max(0, shown - SECOND) // 90, len(images)))
                        images += sector
                        require(len(images) <= 64_000_000, "oversized subtitles")
                    else:
                        stream.write(sector)
            # Some discs ignore repeated film fields and state each unit up to a fifth too short.
            # Unit starts are right, so they show the error. Correct the end of the last unit.
            end = offset + begin + round((until - begin) * min(1.25, real / stated))
    return [*chapters, end - SECOND], subtitles


def write_details(folder, info, chapters, subtitles):
    """Write what the plain MPEG reader does not know as files that FFmpeg can read."""
    lines = [";FFMETADATA1"]
    for begin, end in itertools.pairwise(chapters):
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
            for when, at in cues:
                clock = f"{when // 3600000:02}:{when // 60000 % 60:02}:{when // 1000 % 60:02}"
                lines.append(
                    f"timestamp: {clock}:{when % 1000:03}, filepos: {stream.tell() + at:09x}"
                )
            stream.write(images)
    (folder / "title.idx").write_text("\n".join(lines))


def dvd_command(folder, partial, info):
    """Build the MKV from the copied title.

    FFmpeg's DVD reader drops an AC-3 frame every few seconds. Its plain MPEG reader does not.
    """
    command = ["ffmpeg", "-nostdin", "-v", "error"]
    # FFmpeg would take a long silence for a clock jump and move the whole file. Not every
    # disc gives each picture a time. Some tracks start late, so look further than 5 MB.
    command += ["-copyts", "-itsoffset", "-1", "-fflags", "+genpts", "-probesize", "200M"]
    command += ["-analyzeduration", "1G", "-f", "mpeg", "-i", str(folder / "title.vob")]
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


def inspect(playlist, heartbeat):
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
    # A DVD title is copied to staging before it becomes an MKV.
    return size * 2 if dvd else size, info, height


def convert(playlist, output, info, heartbeat):
    partial = output.with_suffix(".partial")
    require(not partial.is_symlink() and not output.is_symlink(), "unsafe staging path")
    require(not output.exists(), "staged file already exists, inspect before retry")
    require(not partial.exists(), "partial file already exists, inspect before retry")
    scratch = output.with_suffix(".dvd")
    require(not os.path.lexists(scratch), "partial file already exists, inspect before retry")
    audio = ",".join(str(t["id"]) for t in info["tracks"] if t["type"] == "audio")
    command = ["mkvmerge", "--quiet", "-o", str(partial), "--audio-tracks", audio, str(playlist)]
    try:
        if is_dvd(playlist):
            scratch.mkdir()
            details = copy_title(playlist, scratch / "title.vob", heartbeat)
            write_details(scratch, info, *details)
            command = dvd_command(scratch, partial, info)
        text = run(command, heartbeat)
        validate(playlist, partial, info, heartbeat)
        # Flush the validated file before publishing its final name.
        with partial.open("rb") as stream:
            os.fsync(stream.fileno())
        partial.rename(output)
    finally:
        partial.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)
    return messages(text, "Warning")


def validate(playlist, path, info, heartbeat):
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
    require(
        abs(float(probe["format"]["duration"]) - length(parse(playlist))) < 2, "runtime mismatch"
    )
