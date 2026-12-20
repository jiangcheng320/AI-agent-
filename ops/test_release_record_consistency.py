"""Diagnostic gate predicate and audit read consistency, not authorization."""
import json
import tempfile
import unittest
from pathlib import Path

from content_quality.audit_recorder import AuditRecorder
from content_quality.release_gate import ReleaseGate


class ReleaseRecordConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.recorder = AuditRecorder(Path(tmp.name) / 'review')
        self.cid = 'fixture-work'
        self.sha = 'a' * 64
        self.folder = self.recorder.root / self.cid
        self.folder.mkdir()
        self.gate = ReleaseGate(self.recorder)

    def write(self, version=1, **changes):
        record = dict(content_id=self.cid, content_sha256=self.sha, version=version,
                      completed=True, final_decision='PASS', blocking_reasons=[],
                      checks=[], fact_check_results=[], compliance_results={'high_risk': False})
        record.update(changes)
        path = self.folder / f'v{version:03d}-20261217T090000-{self.sha[:6]}.json'
        path.write_text(json.dumps(record), encoding='utf-8')
        return path

    def snapshot(self):
        return self.recorder.latest_matching(self.cid, self.sha)

    def check(self, expected):
        return self.gate.check(content_id=self.cid, content_sha256=self.sha,
                               _expected_record=expected)

    def assert_changed(self, expected):
        result = self.check(expected)
        self.assertFalse(result.ok)
        self.assertFalse(result.trusted)
        self.assertIn('review_record_consistent', [c.name for c in result.checks if not c.ok])

    def test_stable_record_keeps_diagnostic_pass(self):
        self.write()
        result = self.check(self.snapshot())
        self.assertTrue(result.ok)
        self.assertFalse(result.trusted)
        self.assertTrue(next(c.ok for c in result.checks if c.name == 'review_record_consistent'))

    def test_new_pass_cannot_inherit_old_risk_checks(self):
        self.write()
        expected = self.snapshot()
        self.write(2, compliance_results={'high_risk': True})
        self.assert_changed(expected)

    def test_same_version_changed_type_detected(self):
        self.write()
        expected = self.snapshot()
        self.write(compliance_results={'high_risk': 0})
        self.assert_changed(expected)

    def test_new_reject_remains_blocked(self):
        self.write()
        expected = self.snapshot()
        self.write(2, final_decision='REJECT')
        self.assert_changed(expected)

    def test_corrupt_new_record_blocked(self):
        self.write()
        expected = self.snapshot()
        self.write(2).write_text('{', encoding='utf-8')
        self.assert_changed(expected)

    def test_record_appears_after_initial_read(self):
        expected = self.snapshot()
        self.assertIsNone(expected)
        self.write()
        self.assert_changed(expected)

    def test_pending_claim_blocks_previously_complete_record(self):
        self.write()
        expected = self.snapshot()
        (self.folder / f'.v002-{self.sha}.claim').touch()
        self.assert_changed(expected)

    def test_no_snapshot_preserves_diagnostic_api(self):
        self.write()
        result = self.gate.check(content_id=self.cid, content_sha256=self.sha)
        self.assertTrue(result.ok)
        self.assertFalse(result.trusted)
        self.assertNotIn('review_record_consistent', [c.name for c in result.checks])
        with self.assertRaises(PermissionError):
            self.gate.check(content_id=self.cid, content_sha256=self.sha, trusted=True,
                            _expected_record=self.snapshot())


if __name__ == '__main__':
    unittest.main()
