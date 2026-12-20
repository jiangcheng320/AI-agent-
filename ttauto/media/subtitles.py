"""Bounded draft subtitle timing; no speech alignment or publication approval."""
import math
import unicodedata
from pathlib import Path

TIMING_MODE = "estimated_character_weighted"
MAX_CUE_CHARS = 24
MAX_CHARS_PER_SECOND = 12
MIN_CUE_MS = 500
MAX_DURATION_SECONDS = 600
_BREAKS = frozenset("。！？；，、.!?;, ")


def _chunks(text):
    remaining = text
    while remaining:
        stop = min(len(remaining), MAX_CUE_CHARS)
        if stop < len(remaining):
            choices = [i for i in range(MAX_CUE_CHARS // 2, stop)
                       if remaining[i - 1] in _BREAKS]
            if choices:
                stop = choices[-1]
        yield remaining[:stop]
        remaining = remaining[stop:]


def _stamp(ms):
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def plan_subtitles(text, duration):
    """Use exact millisecond boundaries and refuse an unreadably dense draft."""
    if not isinstance(text, str):
        raise ValueError("subtitle text must be a string")
    body = " ".join(text.split())
    if not body or any(unicodedata.category(ch).startswith("C") or ch in "<>{}\\" for ch in body):
        raise ValueError("empty or unsupported subtitle text")
    if (type(duration) not in (int, float) or not math.isfinite(duration)
            or not 1 <= duration <= MAX_DURATION_SECONDS):
        raise ValueError("subtitle duration outside supported range")
    total = round(duration * 1000)
    if len(body) * 1000 > total * MAX_CHARS_PER_SECOND:
        raise ValueError("script too dense for estimated subtitle reading speed")
    chunks = list(_chunks(body))
    # Display text strips boundary whitespace; internal whitespace is preserved.
    chunks = [part.strip() for part in chunks if part.strip()]
    minimum = [max(MIN_CUE_MS, (len(part) * 1000 + MAX_CHARS_PER_SECOND - 1)
                   // MAX_CHARS_PER_SECOND) for part in chunks]
    extra = total - sum(minimum)
    if extra < 0:
        raise ValueError("insufficient duration for all subtitle cues")
    weight = sum(map(len, chunks))
    used = start = 0
    cues = []
    for part, required in zip(chunks, minimum):
        before = extra * used // weight
        used += len(part)
        end = start + required + extra * used // weight - before
        cues.append({"start_ms": start, "end_ms": end, "text": part})
        start = end
    return {"timing_mode": TIMING_MODE, "speech_alignment_verified": False,
            "duration_ms": total, "cues": cues}


def write_subtitles(path, text, duration):
    plan = plan_subtitles(text, duration)
    body = "\n\n".join(f"{i}\n{_stamp(cue['start_ms'])} --> {_stamp(cue['end_ms'])}\n{cue['text']}"
                       for i, cue in enumerate(plan["cues"], 1)) + "\n"
    with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(body)
    return plan
