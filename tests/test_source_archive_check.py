"""Verify real git archive bytes without trusting the manifest's tree claim."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from ops.source_archive_check import verify_archive, checked_manifest


class SourceArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '--template=')
        (self.repo / 'a').mkdir()
        (self.repo / 'a' / '中文.txt').write_bytes('测试\n'.encode())
        (self.repo / 'a.c').write_bytes(b'a\r\n')
        (self.repo / 'run.sh').write_bytes(b'#!/bin/sh\n')
        self.git('add', '.')
        self.git('update-index', '--chmod=+x', 'run.sh')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-m', 'fixture')
        self.commit = self.git('rev-parse', 'HEAD').decode().strip()
        self.tree = self.git('rev-parse', 'HEAD^{tree}').decode().strip()
        self.doc = dict(schema='private-source-manifest-v1', commit=self.commit, tree=self.tree, files=[])
        for entry in self.git('ls-tree', '-r', '-l', '-z', 'HEAD').split(b'\0'):
            if entry:
                info, name = entry.split(b'\t')
                mode, kind, sha, size = info.decode().split()
                self.doc['files'].append(dict(path=name.decode(), mode=mode, sha=sha, size=int(size)))
        self.archive = self.root / 'source.zip'
        self.git('archive', '--format=zip', '--prefix=source/', '-o', str(self.archive), 'HEAD')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'core.autocrlf=false', *args],
                              check=True, capture_output=True).stdout

    def verify(self, doc=None):
        return verify_archive(self.archive, self.doc if doc is None else doc,
                              commit=self.commit, tree=self.tree, prefix='source')

    def rewrite(self, transform):
        with zipfile.ZipFile(self.archive) as src:
            rows = [(i, src.read(i)) for i in src.infolist()]
        with zipfile.ZipFile(self.archive, 'w') as dst:
            for i, data in transform(rows):
                dst.writestr(i, data)

    def test_real_git_zip_round_trip(self):
        before = self.archive.read_bytes()
        result = self.verify()
        self.assertEqual(result['verified_files'], 3)
        self.assertTrue(result['source_bytes_verified'])
        self.assertGreaterEqual(result['mode_checked_files'], 1)
        self.assertEqual(result['executable_modes_verified'], result['mode_checked_files'] == 3)
        for flag in ('git_checkout_verified', 'dependencies_verified', 'deployment_authorized'):
            self.assertIs(result[flag], False)
        self.assertEqual(before, self.archive.read_bytes())

    def test_all_explicit_modes_verified(self):
        modes = {r['path']: int(r['mode'], 8) for r in self.doc['files']}
        def transform(rows):
            for i, data in rows:
                if not i.is_dir():
                    i.create_system = 3
                    i.external_attr = modes[i.filename.removeprefix('source/')] << 16
                yield i, data
        self.rewrite(transform)
        self.assertTrue(self.verify()['executable_modes_verified'])

    def test_manifest_cannot_change_blob_or_tree(self):
        doc = copy.deepcopy(self.doc)
        doc['files'][0]['sha'] = '0' * 40
        with self.assertRaises(ValueError):
            self.verify(doc)
        doc = copy.deepcopy(self.doc)
        doc['tree'] = '0' * 40
        with self.assertRaises(ValueError):
            self.verify(doc)

    def test_duplicate_and_collision_manifest_rejected(self):
        for name in (self.doc['files'][0]['path'], 'a', '../escape', '.git/config'):
            doc = copy.deepcopy(self.doc)
            doc['files'].append(dict(doc['files'][0], path=name))
            with self.subTest(name=name), self.assertRaises(ValueError):
                checked_manifest(doc, commit=self.commit, tree=self.tree)

    def test_missing_file_rejected(self):
        self.rewrite(lambda rows: [(i, d) for i, d in rows if i.filename != 'source/a.c'])
        with self.assertRaises(ValueError):
            self.verify()

    def test_changed_same_length_blob_rejected(self):
        self.rewrite(lambda rows: [(i, b'b\r\n' if i.filename == 'source/a.c' else d) for i, d in rows])
        with self.assertRaises(ValueError):
            self.verify()

    def test_extra_and_traversal_zip_rejected(self):
        for name in ('source/extra', 'source/../escape'):
            with self.subTest(name=name):
                self.git('archive', '--format=zip', '--prefix=source/', '-o', str(self.archive), 'HEAD')
                with zipfile.ZipFile(self.archive, 'a') as z:
                    z.writestr(name, b'extra')
                with self.assertRaises(ValueError):
                    self.verify()

    def test_symlink_and_exec_mode_rejected(self):
        for mode in (0o120777, 0o100644):
            def transform(rows):
                for i, data in rows:
                    if i.filename == 'source/run.sh':
                        i.create_system = 3
                        i.external_attr = mode << 16
                    yield i, data
            self.rewrite(transform)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.verify()

    def test_missing_mode_is_not_verified(self):
        def transform(rows):
            for i, data in rows:
                if not i.is_dir():
                    i.create_system = 0
                yield i, data
        self.rewrite(transform)
        result = self.verify()
        self.assertEqual(result['status'], 'SOURCE_BYTES_VERIFIED_MODE_UNVERIFIED')
        self.assertFalse(result['executable_modes_verified'])
        self.assertTrue(result['source_bytes_verified'])


if __name__ == '__main__':
    unittest.main()
