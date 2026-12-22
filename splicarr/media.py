"""Run media tools against trusted paths and validate their output."""

import json
import os
import struct
import subprocess
import time
from collections import Counter

from .disc import (
    SECTOR,
    Review,
    check_source,
    dvd_cells,
    is_dvd,
    is_navigation,
    length,
    parse,
    require,
    title_number,
    title_reader,
)

# FFmpeg's parser can give an audio frame the time of the next one. Put it back in line.
IN_LINE = "if(lte(abs(TS-PREV_OUTPTS-DURATION),1.5*DURATION),PREV_OUTPTS+DURATION,TS)"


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


def dvd_title(playlist):
    # Without the index pass, NTSC chapters drift by 3.6 seconds an hour.
    options = ["-f", "dvdvideo", "-preindex", "1", "-trim", "0"]
    return [*options, "-title", str(title_number(playlist)), "-i", str(playlist.parent)]


def identify_dvd(playlist, heartbeat):
    """Describe a DVD title like mkvmerge does. Skip streams the disc declares but lacks."""
    command = ["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_chapters"]
    probe = json.loads(run([*command, "-count_packets", *dvd_title(playlist)], heartbeat))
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
                    "stream_id": s["id"],
                },
            }
            for s in probe["streams"]
            if int(s.get("nb_read_packets", 0))
        ],
        "chapters": [{"num_entries": len(probe["chapters"])}],
    }


def shift_timestamps(data, at, offset):
    """Move the presentation and decoding times of every packet in one DVD sector."""
    limit, at = at + SECTOR, at + 14
    while at + 19 <= limit and data[at : at + 3] == b"\0\0\1":
        if data[at + 3] == 0xBD or 0xC0 <= data[at + 3] <= 0xEF:
            for flag, field in ((0x80, at + 9), (0x40, at + 14)):
                if data[at + 7] & flag:
                    # 33 bits, split 3 + 15 + 15 with a marker bit after each part.
                    a, b, c = struct.unpack_from(">BHH", data, field)
                    time = ((a >> 1 & 7) << 30 | b >> 1 << 15 | c >> 1) + offset
                    parts = (
                        a & 0xF1 | (time >> 30 & 7) << 1,
                        time >> 14 & 0xFFFE,
                        time << 1 & 0xFFFE,
                    )
                    struct.pack_into(">BHH", data, field, parts[0], parts[1] | 1, parts[2] | 1)
        at += 6 + int.from_bytes(data[at + 4 : at + 6], "big")


def copy_title(playlist, output, heartbeat):
    """Copy a DVD title to one file. Join the clocks of its recordings into one timeline."""
    title_set, cells = dvd_cells(playlist)
    read, _ = title_reader(playlist, title_set)
    offset, end = 0, None
    with output.open("xb") as stream:
        for first, _, last, _ in cells:
            for start in range(first, last + 1, 4096):
                heartbeat()
                data = bytearray(read(start, min(4096, last + 1 - start)))
                for at in range(0, len(data), SECTOR):
                    if is_navigation(data[at : at + 0x2A]):
                        begin, until = struct.unpack_from(">II", data, at + 0x39)
                        offset += 0 if end is None else end - begin
                        end = until
                    elif offset:
                        shift_timestamps(data, at, offset)
                stream.write(data)


def dvd_command(playlist, vob, partial, info):
    """Take video and audio from the copied title. The disc describes the rest.

    FFmpeg's DVD reader drops an AC-3 frame every few seconds. Its plain MPEG reader does not,
    but knows no languages, chapters or subtitle colors.
    """
    maps, options = [], []
    for n, track in enumerate(info["tracks"]):
        language = track["properties"]["language"]
        options += [f"-metadata:s:{n}", f"language={language}"]
        if track["type"] == "subtitles":
            maps += ["-map", f"1:{track['id']}"]
            continue
        maps += ["-map", f"0:i:{track['properties']['stream_id']}"]
        if track["codec"] == "pcm_dvd":
            # Matroska cannot hold DVD LPCM. FLAC keeps every sample.
            options += [f"-c:{n}", "flac"]
        elif track["type"] == "audio":
            options += [f"-bsf:{n}", f"setts=ts='{IN_LINE}'"]
    # Some tracks start after a studio logo, so look further than the usual 5 MB.
    probe = ["-probesize", "200M", "-analyzeduration", "1G", "-f", "mpeg", "-i", str(vob)]
    # FFmpeg would take a long silence for a clock jump and move the whole file.
    command = ["ffmpeg", "-nostdin", "-v", "error", "-copyts", "-start_at_zero", *probe]
    command += [*dvd_title(playlist), *maps, "-map_chapters", "1", "-c", "copy", *options]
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
    # A DVD title is copied to staging once before it becomes an MKV.
    return size * 2 if dvd else size, info, height


def convert(playlist, output, info, heartbeat):
    partial = output.with_suffix(".partial")
    require(not partial.is_symlink() and not output.is_symlink(), "unsafe staging path")
    require(not output.exists(), "staged file already exists, inspect before retry")
    require(not partial.exists(), "partial file already exists, inspect before retry")
    vob = output.with_suffix(".vob")
    require(not os.path.lexists(vob), "partial file already exists, inspect before retry")
    audio = ",".join(str(t["id"]) for t in info["tracks"] if t["type"] == "audio")
    command = ["mkvmerge", "--quiet", "-o", str(partial), "--audio-tracks", audio, str(playlist)]
    try:
        if is_dvd(playlist):
            copy_title(playlist, vob, heartbeat)
            command = dvd_command(playlist, vob, partial, info)
        text = run(command, heartbeat)
        validate(playlist, partial, info, heartbeat)
        # Flush the validated file before publishing its final name.
        with partial.open("rb") as stream:
            os.fsync(stream.fileno())
        partial.rename(output)
    finally:
        partial.unlink(missing_ok=True)
        vob.unlink(missing_ok=True)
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
