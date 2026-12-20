import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from ops import wheel_lock


class LockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'repo'
        self.wheels = self.base / 'wheels'
        self.root.mkdir()
        self.wheels.mkdir()
        self.git('init', '-q')
        (self.root / 'requirements.txt').write_bytes(b'demo==1.0\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD').decode().strip()
        self.path = self.make_wheel()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], stderr=subprocess.DEVNULL)

    def make_wheel(self, name='demo', version='1.0', tag='py3-none-any', metadata=None, member=None):
        filename = f'{name}-{version}-{tag}.whl'
        path = self.wheels / filename
        with zipfile.ZipFile(path, 'w') as z:
            z.writestr(member or f'{name}-{version}.dist-info/METADATA', metadata or f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')
        return path

    def build(self):
        return wheel_lock.build(self.root, self.sha, self.wheels)

    def test_real_git_and_deterministic_lock(self):
        before = self.path.read_bytes()
        result = self.build()
        self.assertEqual(result, self.build())
        doc = json.loads(result)
        self.assertEqual(doc, {'schema': 'offline-wheel-lock-v1', 'wheels': [{'name': 'demo', 'version': '1.0', 'filename': self.path.name, 'sha256': hashlib.sha256(before).hexdigest()}]})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.git('status', '--porcelain'), b'')

    def test_missing_direct_pin(self):
        self.path.unlink()
        self.make_wheel(version='2.0')
        with self.assertRaises(ValueError): self.build()

    def test_additional_transitive_recorded_not_resolved(self):
        self.make_wheel(name='helper', version='2.0')
        self.assertEqual(len(json.loads(self.build())['wheels']), 2)

    def test_duplicate_distribution(self):
        self.make_wheel(tag='cp313-cp313-win_amd64')
        with self.assertRaises(ValueError): self.build()

    def test_metadata_version_mismatch(self):
        self.make_wheel(metadata='Name: demo\nVersion: 2.0\n')
        with self.assertRaises(ValueError): self.build()

    def test_duplicate_metadata_name(self):
        self.make_wheel(metadata='Name: demo\nName: other\nVersion: 1.0\n')
        with self.assertRaises(ValueError): self.build()

    def test_invalid_metadata_path(self):
        self.make_wheel(member='other-1.0.dist-info/METADATA')
        with self.assertRaises(ValueError): self.build()

    def test_extra_nonwheel(self):
        (self.wheels / 'notes.txt').write_text('extra')
        with self.assertRaises(ValueError): self.build()

    def test_dirty_source(self):
        (self.root / 'requirements.txt').write_text('demo==2.0\n')
        with self.assertRaises(ValueError): self.build()

    def test_bootstrap_refused(self):
        self.make_wheel(name='pip')
        with self.assertRaises(ValueError): self.build()

    def test_corrupt_archive(self):
        self.path.write_bytes(b'invalid zip')
        with self.assertRaises(zipfile.BadZipFile): self.build()


if __name__ == '__main__':
    unittest.main()
