import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path, WindowsPath
from unittest.mock import patch

from ttauto.management_media import media_section, media_view


class ManagementMediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ('media%3F#.db' if isinstance(Path(tmp.name), WindowsPath) else 'media?#.db')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE media_assets(asset_id TEXT PRIMARY KEY, payload_json TEXT)')
            db.executemany('INSERT INTO media_assets VALUES (?,?)', [
                ('private-valid', '{}'), ('private-bad', '{'), ('private-null', None)])

    def test_counts_only_and_read_only(self):
        before = self.path.read_bytes()
        section = media_section(self.path)
        data, alerts = media_view(section)
        self.assertEqual((data['row_count'], data['structurally_valid_count'], data['invalid_count'], data['legacy_null_count']), (3, 1, 1, 1))
        self.assertEqual(alerts, ['MEDIA_PAYLOAD_INVALID', 'MEDIA_PAYLOAD_LEGACY_NULL'])
        self.assertNotIn('private-', repr(section))
        self.assertFalse(data['publish_authorized'])
        self.assertFalse(data['license_validity_verified'])
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_source_not_zero_or_created(self):
        missing = self.path.with_name('missing.db')
        self.assertEqual(media_view(media_section(missing)), (None, ['MEDIA_HEALTH_UNAVAILABLE']))
        self.assertFalse(missing.exists())

    def test_scan_limit_not_partial_success(self):
        with patch('ttauto.media.payload_audit.MAX_ROWS', 1):
            self.assertEqual(media_view(media_section(self.path)), (None, ['MEDIA_HEALTH_UNAVAILABLE']))

    def test_malformed_saved_counts_rejected(self):
        for key, value in [('row_count', 4), ('invalid_count', True), ('legacy_null_count', -1), ('row_count', None)]:
            with self.subTest(key=key):
                section = media_section(self.path)
                section['data'][key] = value
                self.assertEqual(media_view(section), (None, ['MEDIA_HEALTH_UNAVAILABLE']))

    def test_forged_permission_flags_rejected(self):
        for key in ('publish_authorized', 'repair_authorized', 'license_validity_verified'):
            section = media_section(self.path)
            section['data'][key] = True
            self.assertEqual(media_view(section), (None, ['MEDIA_HEALTH_UNAVAILABLE']))

    def test_extra_saved_fields_not_forwarded(self):
        section = media_section(self.path)
        section['data']['raw_payload'] = 'private payload'
        self.assertNotIn('private payload', repr(media_view(section)))

    def test_empty_and_clean_are_structure_only(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM media_assets')
        data, alerts = media_view(media_section(self.path))
        self.assertEqual(data['row_count'], 0)
        self.assertEqual(alerts, [])
        self.assertFalse(data['license_validity_verified'])


if __name__ == '__main__':
    unittest.main()
