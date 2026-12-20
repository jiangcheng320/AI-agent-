"""Conservative completion checks for local FFmpeg video quality scans."""
import math


def scan_duration(probe, max_seconds):
    if getattr(probe, "ok", False) is not True:
        raise ValueError("video probe did not pass")
    duration = getattr(probe, "duration_seconds", None)
    for value in (duration, max_seconds):
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("invalid video duration or scan limit")
    if duration > max_seconds:
        raise ValueError("video exceeds scan duration limit")
    return float(duration)


def scan_command(executable, target, filters):
    return [executable, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info",
            "-xerror", "-progress", "pipe:1", "-i", target, "-map", "0:v:0",
            "-vf", filters, "-an", "-f", "null", "-"]


def scan_error(proc):
    """Require success, final progress marker, and a positive final frame count."""
    if proc.returncode != 0:
        return f"FFmpeg scan failed (exit {proc.returncode})"
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    if "Invalid data found" in stderr or "Error while decoding" in stderr:
        return "FFmpeg reported a decoding error"
    block = {}
    ended = False
    for line in (proc.stdout or b"").decode("utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if ended:
            return "unexpected progress after scan completion"
        block[key] = value.strip()
        if key == "progress":
            if value.strip() == "end":
                frame = block.get("frame", "")
                if not frame.isascii() or not frame.isdecimal() or int(frame) <= 0:
                    return "no decoded video frames confirmed"
                ended = True
            elif value.strip() != "continue":
                return "unknown FFmpeg progress state"
            block = {}
    if not ended:
        return "FFmpeg scan completion not confirmed"
    return ""
