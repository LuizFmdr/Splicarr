"""Run media tools against trusted paths and validate their output."""

import json
import subprocess
import time
from collections import Counter

from .disc import Review, check_source, length, parse, require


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
    if proc.returncode:
        raise Review(f"{args[0]} exit {proc.returncode}")
    return text


def identify(path, heartbeat):
    obj = json.loads(run(["mkvmerge", "-J", str(path)], heartbeat, 240))
    require(not obj.get("errors") and obj.get("tracks"), "could not identify tracks")
    return obj


def tracks(info):
    return Counter(
        (t["type"], t["properties"].get("language", "und"), t["properties"].get("audio_channels"))
        for t in info["tracks"]
        if t["type"] in {"video", "audio", "subtitles"}
    )


def inspect(playlist, heartbeat):
    size = check_source(playlist)
    info = identify(playlist, heartbeat)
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
    require(height in (1080, 2160), f"unmapped resolution {height}")
    return size, info, height


def convert(playlist, output, info, heartbeat):
    partial = output.with_suffix(".partial")
    require(not partial.is_symlink() and not output.is_symlink(), "unsafe staging path")
    require(not output.exists(), "staged file already exists, inspect before retry")
    partial.unlink(missing_ok=True)
    audio = ",".join(str(t["id"]) for t in info["tracks"] if t["type"] == "audio")
    run(
        ["mkvmerge", "--quiet", "-o", str(partial), "--audio-tracks", audio, str(playlist)],
        heartbeat,
    )
    result = identify(partial, heartbeat)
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
                str(partial),
            ],
            heartbeat,
            240,
        )
    )
    require(
        abs(float(probe["format"]["duration"]) - length(parse(playlist))) < 2, "runtime mismatch"
    )
    partial.rename(output)
    return [
        t["properties"].get("language", "und") for t in result["tracks"] if t["type"] == "audio"
    ]
