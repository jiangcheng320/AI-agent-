"""Verify local MP4 stream durations and decoded audio, not speech semantics."""
import array
import json
import math
from pathlib import Path
import subprocess
import sys

RATE = 8000
MAX_SECONDS = 600


def _number(value):
    if type(value) not in (int, float, str):
        raise ValueError("missing or invalid stream timing")
    try:
        n = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("invalid stream timing") from exc
    if not math.isfinite(n):
        raise ValueError("nonfinite stream timing")
    return n


def stream_timing(data, expected, fps):
    expected, fps = _number(expected), _number(fps)
    if not 1 <= expected <= MAX_SECONDS or not 1 <= fps <= 120:
        raise ValueError("output timing outside supported range")
    tolerance = min(0.5, max(0.25, 2 / fps))
    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list) or len(streams) != 2 or not all(isinstance(s, dict) for s in streams):
        raise ValueError("exactly two output streams required")
    by_kind = {s.get("codec_type"): s for s in streams}
    if set(by_kind) != {"audio", "video"}:
        raise ValueError("exactly one audio and one video stream required")
    result = {"tolerance_seconds": tolerance}
    for kind, stream in by_kind.items():
        start, duration = _number(stream.get("start_time")), _number(stream.get("duration"))
        if abs(start) > tolerance or duration <= 0 or abs(duration - expected) > tolerance:
            raise ValueError(f"{kind} stream timing differs from narration")
        result[kind + "_start_seconds"] = start
        result[kind + "_duration_seconds"] = duration
    if abs(result["video_duration_seconds"] - result["audio_duration_seconds"]) > tolerance:
        raise ValueError("audio and video stream durations differ")
    return result


def quiet_report(samples):
    """Measure consecutive quiet 100ms blocks using local AC RMS."""
    block_size = RATE // 10
    quiet = run = longest = 0
    for start in range(0, len(samples), block_size):
        block = samples[start:start + block_size]
        mean = sum(block) / len(block)
        rms = math.sqrt(sum((x - mean) ** 2 for x in block) / len(block))
        if rms < 20:
            quiet += len(block)
            run += len(block)
            longest = max(longest, run)
        else:
            run = 0
    ratio = quiet / len(samples)
    seconds = longest / RATE
    if seconds >= 2.0 or ratio > 0.65:
        raise ValueError("excessive local quiet audio")
    return {"quiet_ratio": round(ratio, 4), "longest_quiet_seconds": round(seconds, 3)}


def pcm_report(raw, expected, tolerance):
    if not raw or len(raw) % 2 or len(raw) > RATE * 2 * (MAX_SECONDS + 1):
        raise ValueError("missing or oversized decoded PCM")
    samples = array.array("h", raw)
    if sys.byteorder != "little":
        samples.byteswap()
    duration = len(samples) / RATE
    if abs(duration - expected) > tolerance:
        raise ValueError("decoded audio duration differs from narration")
    # AC RMS removes constant offsets, which are not audible narration.
    mean = sum(samples) / len(samples)
    peak = max(abs(x - mean) for x in samples)
    rms = math.sqrt(sum((x - mean) ** 2 for x in samples) / len(samples))
    if peak < 100 or rms < 20:
        raise ValueError("decoded audio is silent or extremely quiet")
    return {"decoded_audio_seconds": duration, "decoded_sample_rate": RATE,
            "audio_ac_rms_pcm": round(rms, 2), "speech_verified": False,
            "speech_alignment_verified": False, **quiet_report(samples)}


def _run(command):
    try:
        proc = subprocess.run(command, capture_output=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("output audio inspection failed") from exc
    if proc.returncode != 0:
        raise ValueError("output audio inspection returned failure")
    return proc.stdout


def inspect_output_audio(path, *, ffmpeg, ffprobe, expected, fps):
    if not ffmpeg or not ffprobe or not Path(path).is_file():
        raise ValueError("local output file and FFmpeg/ffprobe required")
    target = str(Path(path).resolve())
    raw = _run([ffprobe, "-v", "error", "-show_streams", "-of", "json", target])
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid output stream metadata") from exc
    result = stream_timing(data, expected, fps)
    raw = _run([ffmpeg, "-v", "error", "-nostdin", "-xerror", "-i", target,
                "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(RATE),
                "-t", str(MAX_SECONDS + 1), "-f", "s16le", "pipe:1"])
    result.update(pcm_report(raw, float(expected), result["tolerance_seconds"]))
    return result
