import contextlib
import importlib.metadata
import io
from pathlib import Path
import subprocess
import tempfile
import unittest

from baseline_preflight import dependency_report, inspect, main


class PreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        (self.root / "requirements.txt").write_bytes(b"demo==1.0\n")
        (self.root / "app.py").write_bytes(b"raise RuntimeError('never execute')\n")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
        self.head = self.git("rev-parse", "HEAD").decode().strip()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args])

    def check(self, expected=None, version=lambda _: "1.0"):
        return inspect(self.root, expected or self.head, version)

    def test_clean_checkout(self):
        before = (self.root / "app.py").read_bytes()
        r = self.check()
        self.assertEqual(r["status"], "PREFLIGHT_OK")
        self.assertEqual(r["tracked_files"], 2)
        self.assertEqual(before, (self.root / "app.py").read_bytes())

    def test_wrong_commit(self):
        r = self.check("a" * 40)
        self.assertFalse(r["source_ok"])
        self.assertEqual(r["dependencies"], [])

    def test_changed_missing_and_extra(self):
        (self.root / "app.py").unlink()
        (self.root / "requirements.txt").write_text("demo==2.0\n")
        (self.root / ".env").write_text("test-only")
        r = self.check()
        self.assertEqual((r["missing_files"], r["extra_files"], r["changed_files"]), (1, 1, 1))
        self.assertFalse(r["source_ok"])

    def test_symlink_rejected(self):
        try:
            (self.root / "link").symlink_to(self.root / "app.py")
        except OSError:
            self.skipTest("symlink unavailable")
        self.assertEqual(self.check()["unsupported_paths"], 1)
        self.assertFalse(self.check()["source_ok"])

    def test_dependency_mismatch(self):
        r = self.check(version=lambda _: "2.0")
        self.assertEqual(r["dependencies"][0]["status"], "MISMATCH")
        self.assertEqual(r["status"], "BLOCKED")

    def test_dependency_missing(self):
        def missing(_):
            raise importlib.metadata.PackageNotFoundError()
        self.assertEqual(self.check(version=missing)["dependencies"][0]["status"], "MISSING")

    def test_invalid_requirement(self):
        for spec in ("", "demo>=1", "demo==1\nDEMO==2"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                dependency_report(spec)

    def test_cli_invalid_commit(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--root", str(self.root), "--commit", "main"]), 2)


if __name__ == "__main__":
    unittest.main()
