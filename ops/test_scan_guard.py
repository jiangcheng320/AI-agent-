import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ttauto.media.scan_guard import scan_command, scan_duration, scan_error

FILTERS = "blackdetect=d=0.2:pix_th=0.10,freezedetect=n=0.001:d=0.5"


def result(code=0, stdout=b"frame=12\nprogress=end\n", stderr=b""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class GuardTests(unittest.TestCase):
    def test_valid_duration(self):
        self.assertEqual(scan_duration(SimpleNamespace(ok=True, duration_seconds=2), 2), 2.0)

    def test_bad_duration_or_probe(self):
        for value in (0, -1, float("nan"), float("inf"), True, "2", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                scan_duration(SimpleNamespace(ok=True, duration_seconds=value), 10)
        for limit in (0, float("nan"), float("inf"), True, 1):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                scan_duration(SimpleNamespace(ok=True, duration_seconds=2), limit)
        with self.assertRaises(ValueError):
            scan_duration(SimpleNamespace(ok=False, duration_seconds=2), 10)

    def test_nonzero_exit_not_success(self):
        self.assertTrue(scan_error(result(1, stderr=b"No such filter")))

    def test_decode_error_even_zero_exit(self):
        self.assertTrue(scan_error(result(stderr=b"Error while decoding")))

    def test_missing_end_or_frames(self):
        for stdout in (b"", b"frame=12\nprogress=continue\n", b"progress=end\n",
                       b"frame=0\nprogress=end\n", b"frame=12\nprogress=continue\nprogress=end\n"):
            with self.subTest(stdout=stdout):
                self.assertTrue(scan_error(result(stdout=stdout)))

    def test_complete_progress(self):
        self.assertEqual(scan_error(result(stdout=b"frame=1\nprogress=continue\nframe=12\nprogress=end\n")), "")

    def test_trailing_progress_rejected(self):
        self.assertTrue(scan_error(result(stdout=b"frame=12\nprogress=end\nframe=13\n")))


@unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg required")
class RealDecodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ffmpeg = shutil.which("ffmpeg")
        self.root = Path(self.tmp.name)

    def fixture(self, source):
        path = self.root / "clip.mp4"
        subprocess.run([self.ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i", source,
                        "-t", "2", "-c:v", "mpeg4", str(path)], check=True, capture_output=True, timeout=20)
        return path

    def scan(self, path, filters=FILTERS):
        return subprocess.run(scan_command(self.ffmpeg, str(path), filters), capture_output=True, timeout=20)

    def test_real_moving_video(self):
        p = self.scan(self.fixture("testsrc2=size=160x120:rate=15"))
        self.assertEqual(scan_error(p), "", p.stderr)
        self.assertNotIn(b"black_start:", p.stderr)
        self.assertNotIn(b"freeze_start:", p.stderr)

    def test_real_black_video(self):
        p = self.scan(self.fixture("color=black:size=160x120:rate=15"))
        self.assertEqual(scan_error(p), "", p.stderr)
        self.assertIn(b"black_start:", p.stderr)
        self.assertIn(b"freeze_start:", p.stderr)

    def test_real_filter_failure(self):
        p = self.scan(self.fixture("testsrc2=size=160x120:rate=15"), "not_a_real_filter")
        self.assertNotEqual(p.returncode, 0)
        self.assertTrue(scan_error(p))

    def test_real_invalid_file(self):
        path = self.root / "broken.mp4"
        path.write_bytes(b"not a video")
        self.assertTrue(scan_error(self.scan(path)))


if __name__ == "__main__":
    unittest.main()
