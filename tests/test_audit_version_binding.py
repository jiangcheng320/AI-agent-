"""Real audit files: ambiguous versions cannot yield a publishing record."""
import json
import tempfile
import unittest
from pathlib import Path

from content_quality.audit_recorder import AuditRecorder
from content_quality.models import ReviewRecord
from content_quality.release_gate import ReleaseGate


class AuditVersionBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rec = AuditRecorder(Path(tmp.name) / 'review')
        self.cid = 'work-1'
        self.sha = 'a' * 64
        self.folder = self.rec.root / self.cid
        self.folder.mkdir()

    def write(self, decision='PASS', sha=None):
        return self.rec.write(ReviewRecord(self.cid, 'article', 1, sha or self.sha,
                                           review_time='2026-12-18T09:00:00+08:00',
                                           completed=True, final_decision=decision))

    def matching(self):
        return self.rec.latest_matching(self.cid, self.sha)

    def legacy(self, name, version, sha=None, decision='PASS'):
        path = self.folder / name
        path.write_text(json.dumps(dict(content_id=self.cid, version=version,
                       content_sha256=sha or self.sha, completed=True,
                       final_decision=decision, blocking_reasons=[])), encoding='utf-8')
        return path

    def test_conflicting_same_version_never_chooses_filename_order(self):
        first = self.legacy('v001-early-aaaaaa.json', 1, decision='REJECT')
        second = self.legacy('v001-later-aaaaaa.json', 1)
        before = first.read_bytes(), second.read_bytes()
        self.assertIsNone(self.matching())
        self.assertEqual(before, (first.read_bytes(), second.read_bytes()))

    def test_duplicate_older_version_blocks_even_with_new_pass(self):
        self.legacy('v001-a-aaaaaa.json', 1)
        self.legacy('v001-b-aaaaaa.json', 1)
        self.legacy('v002-new-aaaaaa.json', 2)
        self.assertIsNone(self.matching())

    def test_filename_prefix_must_match_payload(self):
        self.legacy('v001-wrong-bbbbbb.json', 1)
        self.assertIsNone(self.matching())

    def test_missing_claim_for_current_record_is_not_legacy(self):
        path = Path(self.write().path)
        data = json.loads(path.read_text(encoding='utf-8'))
        (self.folder / data['_audit']['version_claim']).unlink()
        self.assertIsNone(self.matching())

    def test_wrong_claim_binding_rejected(self):
        path = Path(self.write().path)
        data = json.loads(path.read_text(encoding='utf-8'))
        data['_audit']['version_claim'] = '.v002-' + self.sha + '.claim'
        path.write_text(json.dumps(data), encoding='utf-8')
        self.assertIsNone(self.matching())

    def test_claimed_version_cannot_be_satisfied_by_legacy_payload(self):
        self.write('REJECT')
        (self.folder / f'.v002-{self.sha}.claim').touch()
        self.legacy('v002-fake-aaaaaa.json', 2)
        self.assertIsNone(self.matching())

    def test_distinct_hashes_same_numeric_version_are_valid(self):
        self.legacy('v001-first-aaaaaa.json', 1)
        other = 'a' * 6 + 'b' * 58
        self.legacy('v001-other-aaaaaa.json', 1, sha=other, decision='REJECT')
        self.assertEqual(self.matching()['final_decision'], 'PASS')
        self.assertEqual(self.rec.latest_matching(self.cid, other)['final_decision'], 'REJECT')

    def test_normal_claim_and_legacy_history_remain_readable(self):
        self.legacy('v001-old.json', 1, decision='REJECT')
        self.assertEqual(self.write().version, 2)
        self.assertEqual(self.matching()['version'], 2)
        self.assertEqual(len(self.rec.history(self.cid)), 2)

    def test_real_recorder_to_gate_rejects_conflicting_version(self):
        self.write()
        gate = ReleaseGate(self.rec)
        args = dict(content_id=self.cid, content_sha256=self.sha)
        initial = gate.check(**args)
        self.assertTrue(initial.ok)
        self.assertFalse(initial.trusted)
        self.legacy('v001-conflict-aaaaaa.json', 1, decision='REJECT')
        result = gate.check(**args)
        self.assertFalse(result.ok)
        self.assertIn('review_record_exists', result.failed_check_names())

    def test_changed_content_hash_cannot_reuse_old_review(self):
        self.write()
        gate = ReleaseGate(self.rec)
        result = gate.check(content_id=self.cid, content_sha256='b' * 64)
        self.assertFalse(result.ok)
        self.assertIn('review_record_exists', result.failed_check_names())


if __name__ == '__main__':
    unittest.main()
