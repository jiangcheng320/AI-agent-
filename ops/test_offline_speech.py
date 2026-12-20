import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from ttauto.media.offline_speech import LocalEspeakSpeechSource, OfflineSpeechError, inspect_pcm


class SpeechTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def wav(self, amplitude=1000, frames=8000):
        path = self.root / "sample.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(amplitude.to_bytes(2, "little", signed=True) * frames)
        return path

    def test_non_silent_pcm(self):
        report = inspect_pcm(self.wav())
        self.assertEqual(report["duration_seconds"], 1)
        self.assertEqual(report["rms_pcm"], 1000)
        self.assertFalse(report["speech_verified"])

    def test_silent_or_quiet(self):
        for amplitude in (0, 10):
            with self.assertRaises(OfflineSpeechError):
                inspect_pcm(self.wav(amplitude))

    def test_short_audio(self):
        with self.assertRaises(OfflineSpeechError):
            inspect_pcm(self.wav(frames=100))

    def test_truncated_audio(self):
        path = self.wav()
        path.write_bytes(path.read_bytes()[:-100])
        with self.assertRaises(OfflineSpeechError):
            inspect_pcm(path)

    def test_invalid_wav(self):
        path = self.root / "broken.wav"
        path.write_bytes(b"invalid")
        with self.assertRaises(OfflineSpeechError):
            inspect_pcm(path)

    def test_invalid_executable(self):
        for path in ("espeak", self.root / "missing"):
            with self.assertRaises(OfflineSpeechError):
                LocalEspeakSpeechSource(path)

    def test_no_overwrite_or_invalid_text(self):
        exe = self.root / "engine"
        exe.touch()
        source = LocalEspeakSpeechSource(exe)
        dest = self.root / "voice.wav"
        dest.write_bytes(b"keep")
        with patch("subprocess.run") as run:
            with self.assertRaises(OfflineSpeechError):
                source.render("测试", dest)
            for text in ("", "x" * 2001, "a\x00b"):
                with self.assertRaises(OfflineSpeechError):
                    source.render(text, self.root / "new.wav")
            run.assert_not_called()
        self.assertEqual(dest.read_bytes(), b"keep")

    def test_failed_engine_no_output(self):
        exe = self.root / "engine"
        exe.touch()
        source = LocalEspeakSpeechSource(exe)
        with patch("subprocess.run") as run:
            run.return_value.returncode = 1
            with self.assertRaises(OfflineSpeechError):
                source.render("测试", self.root / "voice.wav")
        self.assertFalse((self.root / "voice.wav").exists())
        self.assertIsNone(source.last_report)

    @unittest.skipUnless(shutil.which("espeak"), "local eSpeak required")
    def test_real_chinese_synthesis(self):
        source = LocalEspeakSpeechSource(shutil.which("espeak"))
        path = source.render("今天我们介绍一段本地语音合成测试。", self.root / "speech.m4a")
        self.assertEqual(path.suffix, ".wav")
        self.assertTrue(path.is_file())
        self.assertTrue(source.last_report["diagnostic_only"])
        self.assertFalse(source.last_report["commercial_rights_verified"])
        self.assertGreater(source.last_report["rms_pcm"], 20)
        self.assertFalse(source.last_report["speech_verified"])


if __name__ == "__main__":
    unittest.main()
