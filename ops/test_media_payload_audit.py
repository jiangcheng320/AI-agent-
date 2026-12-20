import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path, WindowsPath
from unittest.mock import patch

from ttauto.media.payload_audit import audit_payloads, main


class MediaPayloadAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ('media%3F#.db' if isinstance(Path(tmp.name), WindowsPath) else 'media?#.db')
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE media_assets (asset_id TEXT PRIMARY KEY, payload_json TEXT)')
        self.db.commit()

    def add(self, aid, raw):
        self.db.execute('INSERT INTO media_assets VALUES (?,?)', (aid, raw))
        self.db.commit()

    def cli(self, path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([str(path)])
        return status, out.getvalue(), err.getvalue()

    def test_mixed_rows_read_only_and_no_raw_payload_leak(self):
        self.add('valid', '{"secret":"private"}')
        self.add('bad', '{"secret":"private"')
        self.add('legacy', None)
        before = self.path.read_bytes()
        report = audit_payloads(self.path)
        self.assertEqual((report['row_count'], report['structurally_valid_count'], report['invalid_count'], report['legacy_null_count']), (3, 1, 1, 1))
        self.assertEqual(report['invalid_asset_ids'], ['bad'])
        self.assertEqual(report['legacy_null_asset_ids'], ['legacy'])
        self.assertFalse(report['publish_authorized'])
        self.assertFalse(report['repair_authorized'])
        self.assertFalse(report['license_validity_verified'])
        status, out, err = self.cli(self.path)
        self.assertEqual(status, 1)
        self.assertNotIn('private', out + err)
        self.assertEqual(self.path.read_bytes(), before)

    def test_valid_and_empty(self):
        self.assertEqual(self.cli(self.path)[0], 0)
        self.add('a', '{}')
        self.assertEqual(self.cli(self.path)[0], 0)

    def test_missing_does_not_create(self):
        missing = self.path.with_name('missing.db')
        self.assertEqual(self.cli(missing)[0], 2)
        self.assertFalse(missing.exists())

    def test_view_refused(self):
        self.db.executescript('DROP TABLE media_assets; CREATE VIEW media_assets AS SELECT 1 AS asset_id, NULL AS payload_json;')
        self.assertEqual(self.cli(self.path)[0], 2)

    def test_limits_fail_without_partial_report(self):
        self.add('a', '{}')
        for limit in ('MAX_ROWS', 'MAX_BYTES'):
            with patch('ttauto.media.payload_audit.' + limit, 0):
                status, out, _ = self.cli(self.path)
                self.assertEqual(status, 2)
                self.assertEqual(out, '')

    def test_invalid_identity_refused(self):
        self.add('', '{}')
        self.assertEqual(self.cli(self.path)[0], 2)

    def test_duplicate_keys_and_nonfinite_detected(self):
        self.add('b', '{"x":1e999}')
        self.add('a', '{"x":1,"x":2}')
        self.assertEqual(audit_payloads(self.path)['invalid_asset_ids'], ['a', 'b'])

    def test_uncommitted_rows_excluded(self):
        self.db.execute('INSERT INTO media_assets VALUES (?,?)', ('uncommitted', '{'))
        self.assertEqual(audit_payloads(self.path)['row_count'], 0)
        self.db.rollback()


if __name__ == '__main__':
    unittest.main()
