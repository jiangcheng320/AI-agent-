import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ttauto.media.subtitles import plan_subtitles, write_subtitles, TIMING_MODE


class SubtitleTests(unittest.TestCase):
    def test_single_cue(self):
        p = plan_subtitles("简短口播", 2.5)
        self.assertEqual(p["cues"], [{"start_ms": 0, "end_ms": 2500, "text": "简短口播"}])
        self.assertEqual(p["timing_mode"], TIMING_MODE)
        self.assertFalse(p["speech_alignment_verified"])

    def test_multiple_cues_no_loss_or_overlap(self):
        text = "河边步道已开放，居民可以散步。公共交通能够抵达入口，沿途设置休息座椅。" * 3
        p = plan_subtitles(text, 15.123)
        cues = p["cues"]
        self.assertGreater(len(cues), 1)
        self.assertEqual("".join(c["text"] for c in cues), text)
        self.assertEqual(cues[0]["start_ms"], 0)
        self.assertEqual(cues[-1]["end_ms"], 15123)
        for c in cues:
            self.assertLessEqual(len(c["text"]), 24)
            self.assertGreaterEqual(c["end_ms"] - c["start_ms"], 500)
            self.assertLessEqual(len(c["text"]) * 1000, 12 * (c["end_ms"] - c["start_ms"]))
        for a, b in zip(cues, cues[1:]):
            self.assertEqual(a["end_ms"], b["start_ms"])

    def test_whitespace_normalization(self):
        self.assertEqual(plan_subtitles(" A\n  B\tC ", 2)["cues"][0]["text"], "A B C")

    def test_bad_duration(self):
        for value in (0, 0.9, -1, float("nan"), float("inf"), True, "2", 601):
            with self.subTest(value=value), self.assertRaises(ValueError):
                plan_subtitles("文本", value)

    def test_empty_or_unsafe_markup(self):
        for value in (None, "", "  ", "a<b>", "{tag}", "a\\N", "a\x00", "a\u202e"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                plan_subtitles(value, 2)

    def test_too_dense(self):
        with self.assertRaisesRegex(ValueError, "too dense"):
            plan_subtitles("内容" * 30, 2)

    def test_minimum_cue_duration_refusal(self):
        with self.assertRaisesRegex(ValueError, "insufficient duration"):
            plan_subtitles("字" * 25, 2.1)

    def test_srt_output_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "subs.srt"
            p = write_subtitles(path, "一段文字。" * 6, 4)
            original = path.read_bytes()
            self.assertEqual(original.decode().count(" --> "), len(p["cues"]))
            self.assertIn(b"00:00:04,000", original)
            with self.assertRaises(FileExistsError):
                write_subtitles(path, "其他内容", 4)
            self.assertEqual(path.read_bytes(), original)

    def test_invalid_input_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "subs.srt"
            with self.assertRaises(ValueError):
                write_subtitles(path, "字" * 100, 1)
            self.assertFalse(path.exists())


@unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg required")
class RealSubtitleTests(unittest.TestCase):
    def test_real_subtitle_burn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = write_subtitles(root / "subs.srt", "First caption. Second caption. Third caption.", 5)
            self.assertGreater(len(p["cues"]), 1)
            def render(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                                       "testsrc2=size=320x240:rate=10", "-t", "5", *args,
                                       "-f", "framemd5", "-"], cwd=root, check=True, capture_output=True, timeout=20).stdout
            plain = render()
            burned = render("-vf", "subtitles=subs.srt")
            frames = lambda data: [s for s in data.splitlines() if s and not s.startswith(b"#")]
            self.assertEqual(len(frames(plain)), 50)
            self.assertEqual(len(frames(burned)), 50)
            self.assertNotEqual(frames(plain), frames(burned))


if __name__ == "__main__":
    unittest.main()
