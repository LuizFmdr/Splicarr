"""Match a subtitle to what is said, using a Whisper server that speaks the Wyoming protocol."""

import bisect
import difflib
import json
import re
import socket
import statistics
import subprocess
from urllib.parse import urlsplit

RATE = 32000  # bytes per second of 16 kHz mono 16-bit sound
# Subtitle language tags and the tags of audio tracks that match them.
LANGUAGES = {
    "en": ("eng", "en"),
    "pt": ("por", "pt"),
    "es": ("spa", "es"),
    "fr": ("fre", "fra", "fr"),
    "de": ("ger", "deu", "de"),
    "it": ("ita", "it"),
    "ja": ("jpn", "ja"),
    "nl": ("dut", "nld", "nl"),
}
# Subtitles timed for one frame rate and played at another.
RATIOS = (1, 24 / 25, 25 / 24, 23.976 / 25, 25 / 23.976, 23.976 / 24, 24 / 23.976)
NEAR = 500  # ms. A line that starts this close to its speech reads as in sync.


def words(text):
    return re.findall(r"\w+", re.sub(r"['’]", "", text.lower()))


def said(block):
    """The words of a cue without markup, sound descriptions and speaker names."""
    text = re.sub(r"<[^>]*>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|♪", " ", block)
    return words(re.sub(r"(?m)^\W*[A-Z][A-Z .'\d]+:", " ", text))


def track(video):
    """The audio stream LAPSE listens to, and its language tag."""
    command = ["ffprobe", "-v", "error", "-select_streams", "a", "-of", "json", "-show_entries"]
    command += ["stream=index:stream_tags=language:stream_disposition=default", str(video)]
    probe = subprocess.run(command, check=True, capture_output=True, timeout=240)
    streams = json.loads(probe.stdout)["streams"]
    chosen = next((s for s in streams if s["disposition"]["default"]), streams[0])
    return chosen["index"], chosen.get("tags", {}).get("language", "und").lower()


def listen(video, stream):
    """The whole soundtrack, with gaps at the start kept so times match the video."""
    # shortcut: held in memory, about 115 MB per hour. Stream it if films get too big.
    command = ["nice", "-n", "10", "ffmpeg", "-v", "error", "-i", str(video), "-map", f"0:{stream}"]
    command += ["-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000"]
    return subprocess.run(
        [*command, "-f", "s16le", "-"], check=True, capture_output=True, timeout=3600
    ).stdout


def hear(server, sound, spans, language):
    heard = []
    for start, end in spans:
        piece = sound[start * RATE // 2000 * 2 : end * RATE // 2000 * 2]
        heard.append((start, words(transcribe(server, piece, language))))
    return heard


def transcribe(server, sound, language):
    address = urlsplit(server)
    shape = {"rate": 16000, "width": 2, "channels": 1}
    events = [
        {"type": "transcribe", "data": {"language": language}},
        {"type": "audio-start", "data": shape},
        {"type": "audio-chunk", "data": shape, "payload_length": len(sound)},
        {"type": "audio-stop"},
    ]
    with socket.create_connection((address.hostname, address.port), timeout=120) as link:
        for event in events:
            link.sendall(json.dumps(event).encode() + b"\n")
            if "payload_length" in event:
                link.sendall(sound)
        with link.makefile("rb") as stream:
            while line := stream.readline(1 << 20):
                event = json.loads(line)
                data = event.get("data") or {}
                if event.get("data_length"):
                    data |= json.loads(stream.read(event["data_length"]))
                stream.read(event.get("payload_length") or 0)
                if event["type"] == "transcript":
                    return data["text"]
    raise ConnectionError("Whisper closed the connection without an answer")


def compare(cues, heard):
    """Line up the words of the cues with the words heard.

    Returns the share of heard words found in the subtitle, and an anchor for every cue that
    opens a stretch of speech: its number and how far it has to move.
    """
    text_words = [
        (word, n if not i else None)
        for n, (_, text) in enumerate(cues)
        for i, word in enumerate(text)
    ]
    sound = [
        (word, start if not i else None) for start, text in heard for i, word in enumerate(text)
    ]
    matcher = difflib.SequenceMatcher(
        None, [w for w, _ in text_words], [w for w, _ in sound], autojunk=False
    )
    found, anchors = 0, []
    for a, b, size in matcher.get_matching_blocks():
        if size < 3:
            continue
        found += size
        for i in range(size - 1):
            cue, start = text_words[a + i][1], sound[b + i][1]
            if cue is not None and start is not None:
                anchors.append((cue, start - cues[cue][0]))
    return found / max(1, len(sound)), anchors


def moves(anchors, count):
    """How far to move each cue: the middle value of the anchors around it.

    A median keeps a sudden jump sudden and ignores a wrong match, however many jumps there are.
    """
    numbers = [cue for cue, _ in anchors]
    result = []
    for cue in range(count):
        i = bisect.bisect_left(numbers, cue)
        near = anchors[max(0, i - 3) : i + 3 + (i < len(numbers) and numbers[i] == cue)]
        result.append(round(statistics.median(move for _, move in near)))
    return result


def near_share(errors, limit=NEAR):
    return sum(abs(error) <= limit for error in errors) / len(errors)


def follow(times, anchors):
    """Move every cue with the anchors around it, at the frame rate that explains them best.

    Returns the share of held-back anchors that end up in sync, and the new cue times.
    """
    starts = [start for start, _ in times]
    best = (0, times)
    for ratio in RATIOS:
        scaled = [(cue, move + starts[cue] * (1 - ratio)) for cue, move in anchors]
        guess = moves(scaled[::2], len(times))
        score = near_share([move - guess[cue] for cue, move in scaled[1::2]])
        if score > best[0]:
            joined = zip(times, moves(scaled, len(times)), strict=True)
            placed = [(round(a * ratio) + by, round(b * ratio) + by) for (a, b), by in joined]
            best = (score, placed)
    return best
