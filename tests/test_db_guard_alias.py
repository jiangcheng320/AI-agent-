import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from ttauto import db_guard as guard


class DatabaseAliasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.prod = self.root / 'production.sqlite'
        with closing(sqlite3.connect(self.prod)) as db, db:
            db.execute('CREATE TABLE tasks(id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO tasks VALUES(1)')
        self.original = self.prod.read_bytes()
        p = patch.object(guard, 'PRODUCTION_DB', self.prod)
        p.start()
        self.addCleanup(p.stop)
        p = patch.dict(os.environ, {guard.ENV_ROLE: '', guard.ENV_ALLOW_PRODUCTION: '',
                                    guard.ENV_ALLOW_UNMARKED: ''})
        p.start()
        self.addCleanup(p.stop)

    def hardlink(self, path):
        try:
            os.link(self.prod, path)
        except OSError as exc:
            self.skipTest(f'hardlink unavailable: {type(exc).__name__}')
        return path

    def test_hardlink_identity(self):
        alias = self.hardlink(self.root / 'alias.sqlite')
        self.assertTrue(guard.same_file(alias, self.prod))
        self.assertEqual(guard.role_of(alias), guard.ROLE_PRODUCTION)

    def test_test_role_cannot_authorize_alias(self):
        alias = self.hardlink(self.root / 'alias.sqlite')
        with patch.dict(os.environ, {guard.ENV_ROLE: 'test', guard.ENV_ALLOW_UNMARKED: '1'}):
            self.assertFalse(guard.write_policy(alias)[0])
            with self.assertRaises(guard.DatabaseWriteRefused):
                guard.assert_write_allowed(alias)
            with self.assertRaises(guard.DatabaseWriteRefused):
                guard.assert_ddl_allowed(alias)
        self.assertEqual(self.prod.read_bytes(), self.original)

    def test_marked_alias_still_production(self):
        alias = self.hardlink(self.root / 'alias.sqlite')
        guard.marker_path(alias).write_text('fixture')
        self.assertEqual(guard.role_of(alias), guard.ROLE_PRODUCTION)
        self.assertFalse(guard.write_policy(alias)[0])

    def test_mark_as_test_refuses_alias(self):
        alias = self.hardlink(self.root / 'alias.sqlite')
        with self.assertRaises(guard.DatabaseWriteRefused):
            guard.mark_as_test(alias)
        self.assertFalse(guard.marker_path(alias).exists())

    def test_even_authorized_production_requires_canonical_path(self):
        alias = self.hardlink(self.root / 'alias.sqlite')
        with patch.dict(os.environ, {guard.ENV_ROLE: 'production', guard.ENV_ALLOW_PRODUCTION: '1'}):
            self.assertTrue(guard.write_policy(self.prod)[0])
            guard.assert_ddl_allowed(self.prod)
            self.assertFalse(guard.write_policy(alias)[0])
            with self.assertRaises(guard.DatabaseWriteRefused):
                guard.assert_ddl_allowed(alias)

    def test_marker_hardlink_not_overwritten(self):
        candidate = self.root / 'new.sqlite'
        self.hardlink(guard.marker_path(candidate))
        with self.assertRaises(guard.DatabaseWriteRefused):
            guard.mark_as_test(candidate)
        self.assertEqual(self.prod.read_bytes(), self.original)

    def test_marker_symlink_not_overwritten(self):
        candidate = self.root / 'new.sqlite'
        try:
            guard.marker_path(candidate).symlink_to(self.prod)
        except OSError:
            self.skipTest('symlink unavailable')
        with self.assertRaises(guard.DatabaseWriteRefused):
            guard.mark_as_test(candidate)
        self.assertEqual(self.prod.read_bytes(), self.original)

    def test_distinct_copy_and_new_marked_db(self):
        candidate = self.root / 'copy.sqlite'
        shutil.copyfile(self.prod, candidate)
        self.assertFalse(guard.same_file(candidate, self.prod))
        self.assertEqual(guard.role_of(candidate), guard.ROLE_UNKNOWN)
        new = self.root / 'new.sqlite'
        marker = guard.mark_as_test(new)
        before = marker.read_bytes()
        self.assertEqual(guard.mark_as_test(new), marker)
        self.assertEqual(marker.read_bytes(), before)
        self.assertTrue(guard.write_policy(new)[0])
        guard.assert_ddl_allowed(new)

    def test_identity_stat_failure_never_authorizes(self):
        candidate = self.root / 'new.sqlite'
        with patch.object(Path, 'samefile', side_effect=PermissionError('fixture')), \
                patch.dict(os.environ, {guard.ENV_ROLE: 'test', guard.ENV_ALLOW_UNMARKED: '1'}):
            self.assertFalse(guard.write_policy(candidate)[0])
            with self.assertRaises(guard.DatabaseWriteRefused):
                guard.assert_ddl_allowed(candidate)
            with self.assertRaises(guard.DatabaseWriteRefused):
                guard.mark_as_test(candidate)


if __name__ == '__main__':
    unittest.main()
