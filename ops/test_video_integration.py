"""Exercise the real local producer with synthetic diagnostic inputs."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ttauto.media.producer import ProducerError, produce_video, LocalAudioSpeechSource
from ttauto.media.offline_speech import LocalEspeakSpeechSource


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local video tools required")
class VideoIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def ffmpeg(self, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                       check=True, capture_output=True, timeout=30)

    def clip(self, name):
        path = self.root / name
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
                    "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path))
        return path

    def voice(self):
        path = self.root / "voice.wav"
        self.ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "3", str(path))
        return LocalAudioSpeechSource(path)

    def produce(self, text, source, clips=None):
        return produce_video(text, self.root / "out.mp4", work_dir=self.root / "work",
                             speech_source=source, clips=clips, diagnostic_only=True,
                             width=320, height=240, fps=15)

    def assert_draft(self, result):
        self.assertTrue(result.ok)
        self.assertTrue(result.diagnostic_only)
        self.assertFalse(result.to_dict()["publish_authorized"])
        self.assertFalse(result.to_dict()["speech_alignment_verified"])
        self.assertTrue(result.probe["has_video_stream"])
        self.assertTrue(result.probe["has_audio_stream"])
        self.assertTrue(result.scan["ran"] and result.scan["ok"])
        self.assertFalse(result.scan["black_segments"])
        self.assertFalse(result.scan["freeze_segments"])
        for path in (result.video_path, result.cover_path, result.subtitle_path, result.audio_path):
            self.assertGreater(Path(path).stat().st_size, 0)

    @unittest.skipUnless(shutil.which("espeak"), "local eSpeak required")
    def test_chinese_diagnostic_pipeline(self):
        source = LocalEspeakSpeechSource(shutil.which("espeak"))
        result = self.produce("今天我们介绍一段本地语音合成测试。", source)
        self.assert_draft(result)
        self.assertEqual(result.speech_diagnostics["engine"], "espeak")
        self.assertFalse(result.speech_diagnostics["speech_verified"])
        self.assertGreater(result.subtitle_cue_count, 0)

    def test_multiple_clips_with_apostrophe_and_space(self):
        result = self.produce("Local test clip.", self.voice(),
                              [self.clip("first clip.mp4"), self.clip("second's clip.mp4")])
        self.assert_draft(result)
        self.assertAlmostEqual(result.duration_seconds, 3, delta=0.25)

    def test_newline_in_concat_path_refused(self):
        first = self.clip("first.mp4")
        second = self.root / "second\nclip.mp4"
        shutil.copyfile(first, second)
        with self.assertRaisesRegex(ProducerError, "control characters"):
            self.produce("Local test clip.", self.voice(), [first, second])
        self.assertFalse((self.root / "out.mp4").exists())


if __name__ == "__main__":
    unittest.main()
