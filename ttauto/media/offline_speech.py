"""Explicit local eSpeak diagnostics; no network service or publication approval."""
import array
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import wave


class OfflineSpeechError(ValueError):
    pass


def inspect_pcm(path):
    """Check bounded mono 16-bit PCM, rejecting silence and truncated audio."""
    try:
        with wave.open(str(path), "rb") as audio:
            rate, count = audio.getframerate(), audio.getnframes()
            if (audio.getnchannels() != 1 or audio.getsampwidth() != 2
                    or not 8000 <= rate <= 48000 or not rate <= count <= rate * 600):
                raise OfflineSpeechError("unsupported PCM format or duration")
            raw = audio.readframes(count)
    except (OSError, EOFError, wave.Error) as exc:
        raise OfflineSpeechError("invalid WAV file") from exc
    if len(raw) != count * 2:
        raise OfflineSpeechError("truncated PCM data")
    values = array.array("h", raw)
    if sys.byteorder != "little":
        values.byteswap()
    peak = max(abs(x) for x in values)
    rms = math.sqrt(sum(x * x for x in values) / count)
    if peak < 100 or rms < 20:
        raise OfflineSpeechError("silent or extremely quiet PCM")
    return {"duration_seconds": count / rate, "sample_rate": rate,
            "peak_pcm": peak, "rms_pcm": round(rms, 2), "speech_verified": False}


class LocalEspeakSpeechSource:
    """Use a trusted, preinstalled executable; diagnostic only until voice QA."""

    def __init__(self, executable):
        path = Path(executable)
        if not path.is_absolute() or not path.is_file():
            raise OfflineSpeechError("explicit absolute local eSpeak executable required")
        self.executable = str(path.resolve())
        self.last_report = None

    def render(self, text, dest):
        self.last_report = None
        if not isinstance(text, str) or not text.strip() or len(text) > 2000 or "\x00" in text:
            raise OfflineSpeechError("invalid or oversized speech text")
        target = Path(dest).with_suffix(".wav")
        if target.exists() or target.is_symlink() or not target.parent.is_dir():
            raise OfflineSpeechError("new WAV destination in existing work directory required")
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / "voice.wav"
            command = [self.executable, "-b", "1", "-v", "zh", "-s", "150", "-w", str(staged), "--stdin"]
            try:
                result = subprocess.run(command, input=text.encode("utf-8"), capture_output=True, timeout=60, check=False)
            except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
                raise OfflineSpeechError("local speech execution failed") from exc
            if result.returncode != 0:
                raise OfflineSpeechError("local speech engine returned failure")
            report = inspect_pcm(staged)
            # WAV is bounded by inspect_pcm before copying. No existing file is replaced.
            with target.open("xb") as output, staged.open("rb") as source:
                import shutil
                shutil.copyfileobj(source, output)
        self.last_report = dict(report, engine="espeak", diagnostic_only=True,
                                engine_warning=bool(result.stderr.strip()), commercial_rights_verified=False)
        return target
