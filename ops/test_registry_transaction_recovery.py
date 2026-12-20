"""Exercise the registry's actual SQLite registration transaction on a temporary database."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.media.registry import MediaRegistry, MediaRegistryError, LICENSE_COLUMNS


class RegistryTransactionRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reg = MediaRegistry(Path(tmp.name) / 'test.db')
        self.addCleanup(self.reg.close)
        self.reg.init_db()
        self.conn = self.reg.conn

    def add(self, url='fixture://asset', **kwargs):
        return self.reg.register(source_url=url, media_type='image', **kwargs)

    def count(self):
        return self.conn.execute('SELECT COUNT(*) FROM media_assets').fetchone()[0]

    def test_register_and_round_trip_license_fields(self):
        data = dict(rights_holder='fixture holder', license_type='cc_by',
                    license_source='platform_terms', license_document_path='fixture.txt',
                    license_document_sha256='a' * 64, license_valid_from='2026-01-01',
                    license_valid_until='perpetual', license_territory='cn',
                    allowed_uses='["editorial","commercial","adapt"]', attribution_required=1,
                    attribution_text='fixture credit', portrait_rights_status='none_applicable')
        rec, created = self.add(**data)
        self.assertTrue(created)
        self.assertEqual(set(self.reg.available_license_columns()), set(LICENSE_COLUMNS))
        self.assertEqual(self.reg.get(rec.asset_id).license_fields(), data)
        self.assertFalse(self.conn.in_transaction)

    def test_duplicate_preserves_original_metadata(self):
        rec, _ = self.add(rights_holder='original', sha256='a' * 64)
        other, created = self.add('fixture://other', rights_holder='other', sha256='a' * 64)
        self.assertFalse(created)
        self.assertEqual(other.asset_id, rec.asset_id)
        self.assertEqual(other.rights_holder, 'original')
        self.assertEqual(self.count(), 1)

    def test_binding_error_releases_transaction(self):
        with self.assertRaises(sqlite3.ProgrammingError):
            self.add(license_type=['invalid binding'])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.count(), 0)
        self.assertTrue(self.add()[1])

    def test_trigger_operational_error_releases_transaction(self):
        self.conn.execute('CREATE TRIGGER invalid_insert BEFORE INSERT ON media_assets '
                          'BEGIN SELECT unavailable_fixture_function(); END')
        with self.assertRaises(sqlite3.OperationalError):
            self.add()
        self.assertFalse(self.conn.in_transaction)
        self.conn.execute('DROP TRIGGER invalid_insert')
        self.assertTrue(self.add()[1])

    def test_rollback_trigger_does_not_mask_integrity_error(self):
        self.conn.execute("CREATE TRIGGER rollback_insert BEFORE INSERT ON media_assets "
                          "BEGIN SELECT RAISE(ROLLBACK, 'fixture rejection'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.count(), 0)
        self.conn.execute('DROP TRIGGER rollback_insert')
        self.assertTrue(self.add()[1])

    def test_commit_failure_rolls_back_insert(self):
        def authorizer(action, arg1, arg2, db, trigger):
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == 'COMMIT':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.conn.set_authorizer(authorizer)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.add()
        finally:
            self.conn.set_authorizer(None)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.count(), 0)
        self.assertTrue(self.add()[1])

    def test_integrity_error_rolls_back_and_remains_error(self):
        self.conn.execute("CREATE TRIGGER reject_insert BEFORE INSERT ON media_assets "
                          "BEGIN SELECT RAISE(ABORT, 'fixture rejection'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.count(), 0)
        self.conn.execute('DROP TRIGGER reject_insert')
        self.assertTrue(self.add()[1])

    def test_invalid_attribution_and_reserved_key_rejected_before_write(self):
        for args in ({'attribution_required': True}, {'payload': {'license_history': []}}):
            with self.subTest(args=args), self.assertRaises(MediaRegistryError):
                self.add(**args)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.count(), 0)


if __name__ == '__main__':
    unittest.main()
