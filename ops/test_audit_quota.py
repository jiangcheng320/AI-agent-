import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from audit_quota import audit, main


class QuotaAuditTests(unittest.TestCase):
    def setUp(self):
        self.config = {"limits": {"daily_target": 15, "article_target": 10,
                                  "micro_post_target": 2, "video_target": 5,
                                  "publish_daily_cap": 10}}
        self.source = "MAX_READY = 5\nMAX_ATTEMPTS = 12\n"

    def test_baseline_conflict(self):
        r = audit(self.config, self.source)
        self.assertEqual(r["issues"], ["DAILY_TARGET_MISMATCH"])
        self.assertEqual(r["sum_type_targets"], 17)
        self.assertEqual(r["legacy_micro_post_batch"]["MAX_READY"], 5)

    def test_independent_publish_cap_and_batch(self):
        self.config["limits"]["daily_target"] = 17
        self.assertEqual(audit(self.config, self.source)["status"], "CONSISTENT_CHECKED_FIELDS")

    def test_invalid_counts(self):
        for invalid in (None, True, -1, "15", 1.5):
            with self.subTest(invalid=invalid):
                self.config["limits"]["daily_target"] = invalid
                with self.assertRaises(ValueError):
                    audit(self.config, self.source)

    def test_attempts_too_low(self):
        self.assertIn("LEGACY_ATTEMPTS_BELOW_READY", audit(self.config, "MAX_READY = 5\nMAX_ATTEMPTS = 4")["issues"])

    def test_bad_constants(self):
        for source in ("", self.source + "MAX_READY = 4\n", "MAX_READY = f()\nMAX_ATTEMPTS = 5"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                audit(self.config, source)

    def test_does_not_execute_source(self):
        audit(self.config, self.source + "raise RuntimeError('not executed')\n")

    def test_cli_read_only_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "ops/hooks/orchestrate.py"
            path.parent.mkdir(parents=True)
            path.write_text(self.source)
            cfg = root / "config.yaml"
            cfg.write_text(json.dumps(self.config))
            before = cfg.read_bytes(), path.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--root", tmp]), 1)
            self.assertEqual(json.loads(out.getvalue())["status"], "CONFLICT")
            self.assertEqual(before, (cfg.read_bytes(), path.read_bytes()))
            self.config["limits"]["daily_target"] = 17
            cfg.write_text(json.dumps(self.config))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root", tmp]), 0)
            cfg.unlink()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--root", tmp]), 2)
            self.assertEqual(json.loads(out.getvalue())["status"], "INVALID_INPUT")


if __name__ == "__main__":
    unittest.main()
