"""Exercise real audit files and version selection, without authorizing publication."""
import json
import tempfile
import unittest
from pathlib import Path

from content_quality.audit_recorder import AuditRecorder
from content_quality.models import ReviewRecord


class AuditMatchingIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rec = AuditRecorder(Path(self.tmp.name) / 'review')
        self.cid = 'work-1'
        self.sha = 'a' * 64
        self.folder = self.rec.root / self.cid
        self.folder.mkdir()

    def write(self, decision='PASS', sha=None):
        return self.rec.write(ReviewRecord(self.cid, 'article', 1, sha or self.sha,
                                           review_time='2026-12-17T09:00:00+08:00',
                                           completed=True, final_decision=decision))

    def legacy(self, version, decision='PASS', sha=None, **patch):
        sha = sha or self.sha
        p = self.folder / f'v{version:03d}-20261217T090000-{sha[:6]}.json'
        data = dict(content_id=self.cid, version=version, content_sha256=sha,
                    final_decision=decision, completed=True, blocking_reasons=[])
        data.update(patch)
        p.write_text(json.dumps(data), encoding='utf-8')
        return p

    def matching(self):
        return self.rec.latest_matching(self.cid, self.sha)

    def test_real_write_and_read_preserve_history(self):
        first = self.write()
        before = Path(first.path).read_bytes()
        second = self.write('REJECT')
        self.assertEqual(second.version, 2)
        self.assertEqual(self.matching()['final_decision'], 'REJECT')
        self.assertEqual(Path(first.path).read_bytes(), before)
        self.assertEqual(len(self.rec.index_entries()), 2)

    def test_numeric_version_order_at_thousand(self):
        self.legacy(999)
        self.assertEqual(self.write('REJECT').version, 1000)
        self.assertEqual(self.matching()['final_decision'], 'REJECT')
        self.assertEqual(self.matching()['version'], 1000)

    def test_corrupt_newest_does_not_restore_pass(self):
        self.write()
        latest = self.write('REJECT')
        Path(latest.path).write_text('{', encoding='utf-8')
        self.assertIsNone(self.matching())

    def test_duplicate_decisions_rejected(self):
        self.write()
        p = self.legacy(2, 'REJECT')
        p.write_text(p.read_text().replace('"final_decision": "REJECT"',
                                           '"final_decision": "REJECT", "final_decision": "PASS"'),
                     encoding='utf-8')
        self.assertIsNone(self.matching())

    def test_invalid_completion_or_identity_refused(self):
        self.write()
        p = self.legacy(2, completed='false')
        self.assertIsNone(self.matching())
        p.unlink()
        self.legacy(2, content_id='different-work')
        self.assertIsNone(self.matching())

    def test_unfinished_newest_claim_blocks_old_record(self):
        self.write()
        (self.folder / f'.v002-{self.sha}.claim').touch()
        self.assertIsNone(self.matching())
        self.assertEqual(self.write('REJECT').version, 3)
        self.assertEqual(self.matching()['final_decision'], 'REJECT')

    def test_other_valid_hash_and_claim_do_not_override_matching(self):
        self.write()
        other = 'a' * 6 + 'b' * 58
        self.legacy(50, 'REJECT', sha=other)
        (self.folder / f'.v051-{other}.claim').touch()
        self.assertEqual(self.matching()['version'], 1)
        self.assertIsNone(self.rec.latest_matching(self.cid, other))

    def test_non_object_and_nonfinite_record_refused(self):
        self.write()
        p = self.legacy(2)
        for raw in ('[]', p.read_text().replace('"completed": true', '"completed": true, "bad": 1e9999')):
            with self.subTest(raw=raw):
                p.write_text(raw, encoding='utf-8')
                self.assertIsNone(self.matching())

    def test_mismatched_filename_version_and_bad_filename_refused(self):
        self.write()
        p = self.legacy(2)
        data = json.loads(p.read_text())
        data['version'] = 3
        p.write_text(json.dumps(data), encoding='utf-8')
        self.assertIsNone(self.matching())
        p.unlink()
        (self.folder / 'vbad.json').write_text(json.dumps(data), encoding='utf-8')
        self.assertIsNone(self.matching())

    def test_missing_content_has_no_record(self):
        self.assertIsNone(self.matching())
        self.assertIsNone(self.rec.latest_matching('missing-work', self.sha))


if __name__ == '__main__':
    unittest.main()
