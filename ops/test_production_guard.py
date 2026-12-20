import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ttauto.media.production_guard import (
    STREAM_MAP, new_paths, require_visual_input, validate_narration, validate_output,
)


def probe(**changes):
    values = dict(ok=True, has_video_stream=True, has_audio_stream=True, duration_seconds=2.0)
    values.update(changes)
    return SimpleNamespace(**values)


class ProductionGuardTests(unittest.TestCase):
    def test_no_clip_default_refused(self):
        with self.assertRaises(ValueError):
            require_visual_input([], False)

    def test_diagnostic_explicit(self):
        require_visual_input([], True)
        require_visual_input(["clip.mp4"], False)
        with self.assertRaises(ValueError):
            require_visual_input([], "true")

    def test_new_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = new_paths(root / "work", root / "out.mp4", root / "cover.jpg")
            self.assertEqual(paths, (root / "work", root / "out.mp4", root / "cover.jpg"))
            self.assertFalse(paths[0].exists())

    def test_existing_paths_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out.mp4"
            out.write_bytes(b"keep")
            with self.assertRaises(ValueError):
                new_paths(root / "work", out, root / "cover.jpg")
            self.assertEqual(out.read_bytes(), b"keep")
            (root / "work").mkdir()
            with self.assertRaises(ValueError):
                new_paths(root / "work", root / "new.mp4", root / "cover.jpg")

    def test_alias_or_work_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for out, cover in ((root / "a", root / "a"), (root / "work" / "a", root / "b"),
                               (root / "a", root / "a" / "b")):
                with self.assertRaises(ValueError):
                    new_paths(root / "work", out, cover)

    def test_narration_invalid(self):
        for changes in ({"has_audio_stream": False}, {"ok": False}, {"duration_seconds": float("nan")}, {"duration_seconds": 0}):
            with self.assertRaises(ValueError):
                validate_narration(probe(**changes))
        self.assertEqual(validate_narration(probe()), 2.0)

    def test_output_requires_audio_and_video(self):
        for changes in ({"has_audio_stream": False}, {"has_video_stream": False}, {"ok": False}):
            with self.assertRaises(ValueError):
                validate_output(probe(**changes), 2, 30)

    def test_duration_tolerance(self):
        self.assertEqual(validate_output(probe(duration_seconds=2.2), 2, 30), 2.2)
        for duration in (1.5, 2.5, float("inf"), 0):
            with self.assertRaises(ValueError):
                validate_output(probe(duration_seconds=duration), 2, 30)

    def test_bad_expected_duration_or_fps(self):
        for expected, fps in ((float("nan"), 30), (2, 0), (2, True)):
            with self.assertRaises(ValueError):
                validate_output(probe(), expected, fps)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
class RealMappingTests(unittest.TestCase):
    def test_explicit_narration_replaces_clip_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip, voice, out = (root / name for name in ("clip.mkv", "voice.wav", "out.mkv"))
            def run(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=20)
            run("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "2", "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(clip))
            run("-f", "lavfi", "-i", "sine=frequency=880:sample_rate=16000", "-t", "2", str(voice))
            run("-i", str(clip), "-i", str(voice), *STREAM_MAP, "-c:v", "copy", "-c:a", "pcm_s16le", str(out))
            data = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out)], check=True, capture_output=True, timeout=20).stdout)
            streams = data["streams"]
            audio = [s for s in streams if s["codec_type"] == "audio"]
            self.assertEqual(len(audio), 1)
            self.assertEqual(audio[0]["sample_rate"], "16000")
            validate_output(probe(duration_seconds=float(data["format"]["duration"])), 2, 15)


if __name__ == "__main__":
    unittest.main()
