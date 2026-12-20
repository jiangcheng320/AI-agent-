import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import baseline_preflight as baseline
from ops import source_handoff as handoff


class CheckoutIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'repo'
        self.root.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        (self.root / 'requirements.txt').write_bytes(b'demo==1.0\n')
        (self.root / 'app.py').write_bytes(b'print(1)\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'original')
        self.sha = self.git('rev-parse', 'HEAD').decode().strip()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], stderr=subprocess.DEVNULL)

    def check(self):
        return baseline.inspect(self.root, self.sha, lambda _: '1.0')

    def replace(self):
        (self.root / 'app.py').write_bytes(b'print(2)\n')
        self.git('add', 'app.py')
        self.git('commit', '-qm', 'replacement')
        alternate = self.git('rev-parse', 'HEAD').decode().strip()
        self.git('replace', self.sha, alternate)
        self.git('update-ref', 'HEAD', self.sha)

    def test_clean_source(self):
        self.assertTrue(self.check()['source_ok'])

    def test_replaced_commit_cannot_validate_alternate_bytes(self):
        self.replace()
        self.assertEqual(self.git('rev-parse', 'HEAD').decode().strip(), self.sha)
        self.assertFalse(self.check()['source_ok'])
        self.assertEqual(self.check()['changed_files'], 1)

    def test_replacement_cannot_change_bundle_content(self):
        self.replace()
        (self.root / 'app.py').write_bytes(b'print(1)\n')
        self.assertTrue(self.check()['source_ok'])
        out = self.base / 'export'
        report = handoff.export_bundle(self.root, self.sha, out)
        dest = self.base / 'imported'
        handoff.import_bundle(out / 'source.bundle', self.sha, report['bundle_sha256'], dest)
        self.assertEqual((dest / 'checkout/app.py').read_bytes(), b'print(1)\n')

    @unittest.skipIf(os.name == 'nt', 'POSIX executable mode')
    def test_unexpected_executable_bit(self):
        (self.root / 'app.py').chmod(0o755)
        r = self.check()
        self.assertFalse(r['source_ok'])
        self.assertEqual(r['mode_mismatches'], 1)
        self.assertEqual(r['changed_files'], 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX executable mode')
    def test_missing_executable_bit(self):
        p = self.root / 'app.py'
        p.chmod(0o755)
        self.git('add', 'app.py')
        self.git('commit', '-qm', 'executable')
        self.sha = self.git('rev-parse', 'HEAD').decode().strip()
        self.assertTrue(self.check()['source_ok'])
        p.chmod(0o644)
        self.assertFalse(self.check()['source_ok'])

    def test_linked_directory_not_traversed(self):
        outside = self.base / 'outside'
        outside.mkdir()
        with patch.object(Path, 'is_junction', create=True, side_effect=lambda: False):
            try:
                (self.root / 'linked').symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest('symlink unavailable')
            self.assertFalse(self.check()['source_ok'])
            self.assertEqual(self.check()['unsupported_paths'], 1)


if __name__ == '__main__':
    unittest.main()
