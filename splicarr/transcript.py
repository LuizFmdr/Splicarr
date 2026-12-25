"""Match a subtitle to what is said, using a Whisper server that speaks the Wyoming protocol."""

import bisect
import difflib
import json
import re
import socket
import statistics
import subprocess
from itertools import pairwise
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
PIECE = 2000  # ms. Lines whose shift differs less than this belong to the same segment.
REACH = 8000  # ms. How far a segment may go on past the last line that was recognized.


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


def overlap(cues, heard):
    """The share of heard three-word phrases found in the subtitle, wherever they are."""

    def triples(words):
        return list(zip(words, words[1:], words[2:], strict=False))

    known = set(triples([word for _, line in cues for word in line]))
    said = [phrase for _, text in heard for phrase in triples(text)]
    return sum(phrase in known for phrase in said) / max(1, len(said))


def phrases(text, sound):
    matcher = difflib.SequenceMatcher(None, text, sound, autojunk=False)
    return [block for block in matcher.get_matching_blocks() if block.size >= 3]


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
    found, anchors = 0, []
    for a, b, size in phrases([w for w, _ in text_words], [w for w, _ in sound]):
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


def spoken(line, start, end, heard):
    """The share of a line's words that are heard around the time it is shown."""
    near = {w for a, b, said in heard if a < end + 1000 and b > start - 1000 for w in said}
    return sum(word in near for word in line) / max(1, len(line))


def pieces(cues, heard):
    """Groups of lines that are shifted alike, as (cue, shift, whether the shift is exact).

    A line inside a longer stretch of speech gets its time from its place among the words.
    """
    text = [(word, n, not i) for n, (_, line) in enumerate(cues) for i, word in enumerate(line)]
    sound = [
        (word, start + (end - start) * i // len(line), not i)
        for start, end, line in heard
        for i, word in enumerate(line)
    ]
    found = []
    for a, b, size in phrases([w for w, *_ in text], [w for w, *_ in sound]):
        matched = zip(text[a : a + size], sound[b : b + size], strict=True)
        for (_, cue, opens), (_, time, exact) in matched:
            if not opens:
                continue
            shift = time - cues[cue][0]
            gaps = [abs(statistics.median(s for _, s, _ in p[-5:]) - shift) for p in found]
            if gaps and min(gaps) <= PIECE:
                found[gaps.index(min(gaps))].append((cue, shift, exact))
            else:
                found.append([(cue, shift, exact)])
    return sorted((piece for piece in found if len(piece) >= 4), key=len, reverse=True)


def arrange(times, cues, heard):
    """Find where each cue is said when segments are missing or in another order.

    Takes the speech as (start, end, words). Returns the new time of every cue that belongs
    in the video. The others are left out: shown anywhere, they would be wrong.
    """
    placed, shifts = {}, {}

    def place(cue, shift):
        placed[cue] = tuple(time + shift[cue] for time in times[cue])
        shifts[cue] = shift

    while True:
        # A repeated phrase can match in the wrong place. The largest piece goes first and also
        # claims the lines heard at its shift, so a repeat finds nothing left to match.
        busy = placed.values()
        found = pieces(
            [(start, [] if n in placed else line) for n, (start, line) in enumerate(cues)],
            [(a, b, [] if any(s < b and e > a for s, e in busy) else w) for a, b, w in heard],
        )
        if not found:
            break
        piece, *others = found
        others = {cue for other in others for cue, *_ in other}
        exact = [(cue, shift) for cue, shift, sharp in piece if sharp]
        middle = round(statistics.median(shift for _, shift, _ in piece))
        shift = moves(exact, len(cues)) if exact else [middle] * len(cues)
        for cue, *_ in piece:
            place(cue, shift)
        for cue in range(piece[0][0], piece[-1][0]):
            start, end = (time + shift[cue] for time in times[cue])
            if cue not in placed and cue not in others and len(cues[cue][1]) > 2:
                if spoken(cues[cue][1], start, end, heard) >= 0.6:
                    place(cue, shift)

    # Lines nobody recognized, such as songs and noises, follow the piece around them.
    known = sorted(placed)
    for cue in sorted(set(range(len(times))) - set(known)) if known else ():
        i = bisect.bisect(known, cue)
        before, after = known[max(0, i - 1) : i], known[i : i + 1]
        inside = before and after and shifts[before[0]] is shifts[after[0]]
        for near in before + after:
            start, end = (time + shifts[near][cue] for time in times[cue])
            gap = max(start - placed[near][1], placed[near][0] - end)
            if (inside or gap <= REACH) and not any(
                s < end - 200 and e > start + 200 for s, e in placed.values()
            ):
                placed[cue] = start, end
                break
    return placed


def fill(times, placed, length):
    """Give the cues that arrange left out a place, wherever the video has room for them.

    Speech that LAPSE did not find is never heard, so a cue without a place can still be said.
    Cues of another video have no room: the ones around them follow each other, or the video
    starts or ends there. Returns only the cues that were added.
    """
    added, starts = {}, [start for start, _ in placed.values()]
    for before, after in pairwise([-1, *sorted(placed), len(times)]):
        near = [cue for cue in (before, after) if cue in placed]
        first, last = max(before, 0), min(after, len(times) - 1)
        span = times[last][0] - times[first][0]
        # The next line in the video can be from anywhere in the subtitle.
        end = placed[after][0] if after in placed else length
        opens = placed[before][0] if before in placed else max([0, *(s for s in starts if s < end)])
        closes = min([end, *(s for s in starts if s > opens)])
        if span - (closes - opens) > max(REACH, span / 2):
            continue
        moves = [placed[cue][0] - times[cue][0] for cue in near]
        for cue in range(before + 1, after):
            # Where the move changes in between, it changes bit by bit.
            way = (times[cue][0] - times[first][0]) / max(1, span)
            move = round(moves[0] + (moves[-1] - moves[0]) * way)
            added[cue] = tuple(time + move for time in times[cue])
    return added


def said_when_shown(server, sound, lines, language, shift=0):
    """Listen only while a sample of lines is shown, and count their words that are said then.

    Of five episodes, right times gave 0.72 to 0.82 and times two seconds off at most 0.34.
    """
    lines = [line for line in lines if len(line[2]) >= 4]
    lines = lines[:: len(lines) // 20 + 1]
    if len(lines) < 5:
        return 0
    spans = [(max(0, start + shift), end + shift) for start, end, _ in lines]
    said = [set(text) for _, text in hear(server, sound, spans, language)]
    return statistics.mean(
        sum(word in near for word in text) / len(text)
        for (*_, text), near in zip(lines, said, strict=True)
    )


def on_time(server, sound, lines, language):
    """The best share of words said when shown, and how far all lines should move for it."""
    shares = {
        shift: said_when_shown(server, sound, lines, language, shift)
        for shift in (0, -NEAR, NEAR)
    }
    # Captions often run slightly late, so only a clear gain is a reason to move them.
    best = max(shares, key=lambda shift: shares[shift] - 0.1 * (shift != 0))
    return shares[best], best
