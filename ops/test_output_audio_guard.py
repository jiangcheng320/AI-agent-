import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ttauto.media.output_audio_guard import stream_timing, pcm_report, inspect_output_audio
from ttauto.media.producer import QualityFailedError, LocalAudioSpeechSource, produce_video


def streams(audio="2", video="2", start="0"):
    return {"streams": [{"codec_type": "video", "start_time": "0", "duration": video},
                        {"codec_type": "audio", "start_time": start, "duration": audio}]}


class TimingTests(unittest.TestCase):
    def test_equal_tracks(self):
        self.assertEqual(stream_timing(streams(), 2, 30)["audio_duration_seconds"], 2)

    def test_short_track_or_offset(self):
        for data in (streams(audio="1"), streams(video="1"), streams(start="0.5"), streams("1.8", "2.2")):
            with self.subTest(data=data), self.assertRaises(ValueError):
                stream_timing(data, 2, 30)

    def test_unknown_timing(self):
        for value in (None, "N/A", "nan", "inf", True):
            with self.assertRaises(ValueError):
                stream_timing(streams(audio=value), 2, 30)

    def test_extra_or_duplicate_streams(self):
        for data in ({"streams": streams()["streams"] + [streams()["streams"][1]]}, {"streams": [streams()["streams"][0]] * 2}):
            with self.assertRaises(ValueError):
                stream_timing(data, 2, 30)

    def test_pcm_rejects_silence_and_dc(self):
        for sample in (0, 1000):
            with self.assertRaises(ValueError):
                pcm_report(sample.to_bytes(2, "little", signed=True) * 16000, 2, 0.25)

    def test_pcm_rejects_short_and_odd(self):
        for raw in (b"", b"\x00", b"\x01\x00" * 8000):
            with self.assertRaises(ValueError):
                pcm_report(raw, 2, 0.25)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local tools required")
class RealAudioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def ff(self, *args):
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)

    def fixture(self, audio, seconds):
        path = self.root / "clip.mp4"
        self.ff("-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15:duration=2", "-f", "lavfi", "-i", audio + ":duration=" + str(seconds), "-c:v", "libx264", "-c:a", "aac", str(path))
        return path

    def inspect(self, path):
        return inspect_output_audio(path, ffmpeg=shutil.which("ffmpeg"), ffprobe=shutil.which("ffprobe"), expected=2, fps=15)

    def test_real_audible_track(self):
        report = self.inspect(self.fixture("sine=frequency=440:sample_rate=16000", 2))
        self.assertGreater(report["audio_ac_rms_pcm"], 20)
        self.assertFalse(report["speech_verified"])

    def test_real_short_audio_despite_full_video(self):
        with self.assertRaisesRegex(ValueError, "audio stream timing"):
            self.inspect(self.fixture("sine=frequency=440:sample_rate=16000", 1))

    def test_real_silent_track(self):
        with self.assertRaisesRegex(ValueError, "silent"):
            self.inspect(self.fixture("anullsrc=r=16000:cl=mono", 2))

    def test_producer_rejects_silent_final_output(self):
        voice = self.root / "silent.wav"
        self.ff("-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "2", str(voice))
        out = self.root / "out.mp4"
        with self.assertRaisesRegex(QualityFailedError, "silent"):
            produce_video("诊断测试", out, work_dir=self.root / "work", speech_source=LocalAudioSpeechSource(voice), diagnostic_only=True, width=320, height=240, fps=15)
        self.assertFalse(out.exists())
        self.assertFalse(out.with_suffix(".jpg").exists())


if __name__ == "__main__":
    unittest.main()
