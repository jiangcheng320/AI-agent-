"""Preflight and output checks for controlled local video drafts."""
import math
from pathlib import Path


STREAM_MAP = ("-map", "0:v:0", "-map", "1:a:0")


def require_visual_input(clips, diagnostic_only):
    if type(diagnostic_only) is not bool:
        raise ValueError("diagnostic_only must be a boolean")
    if not clips and not diagnostic_only:
        raise ValueError("local video clips required; test patterns require diagnostic_only=True")


def new_paths(work, output, cover):
    paths = [Path(p) for p in (work, output, cover)]
    if any(p.exists() or p.is_symlink() for p in paths):
        raise ValueError("work and output paths must be new")
    work, output, cover = (p.resolve() for p in paths)
    resolved = (work, output, cover)
    if any(a == b or a in b.parents for i, a in enumerate(resolved) for j, b in enumerate(resolved) if i != j):
        raise ValueError("output and cover must be distinct and outside the work directory")
    return work, output, cover


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def validate_narration(probe):
    if (getattr(probe, "ok", False) is not True or getattr(probe, "has_audio_stream", False) is not True
            or not _positive(getattr(probe, "duration_seconds", None))):
        raise ValueError("narration audio or duration not verified")
    return float(probe.duration_seconds)


def validate_output(probe, expected_duration, fps):
    if (getattr(probe, "ok", False) is not True or getattr(probe, "has_video_stream", False) is not True
            or getattr(probe, "has_audio_stream", False) is not True):
        raise ValueError("output must contain verified video and audio streams")
    duration = getattr(probe, "duration_seconds", None)
    if not all(_positive(v) for v in (duration, expected_duration, fps)):
        raise ValueError("invalid output duration or frame rate")
    if abs(duration - expected_duration) > max(0.25, 2 / fps):
        raise ValueError("output duration differs from narration")
    return float(duration)
