"""Run media tools against trusted paths and validate their output."""

import json
import os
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
    require(not partial.exists(), "partial file already exists, inspect before retry")
    audio = ",".join(str(t["id"]) for t in info["tracks"] if t["type"] == "audio")
    try:
        text = run(
            ["mkvmerge", "--quiet", "-o", str(partial), "--audio-tracks", audio, str(playlist)],
            heartbeat,
        )
        validate(playlist, partial, info, heartbeat)
        # Flush the validated file before publishing its final name.
        with partial.open("rb") as stream:
            os.fsync(stream.fileno())
        partial.rename(output)
    finally:
        partial.unlink(missing_ok=True)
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
