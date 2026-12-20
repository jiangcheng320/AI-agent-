"""Exercise real Git and dependency preflight with disposable test sources."""
import importlib.metadata
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import offline_suite as suite
from ops.baseline_preflight import inspect


class OfflinePreflightChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'checkout'
        self.root.mkdir()
        self.dest = self.base / 'reports'
        for name in suite.SUITES:
            (self.root / name).mkdir()
            (self.root / name / 'test_sample.py').write_text('def test_ok(): pass\n', encoding='utf-8')
        (self.root / 'pytest.ini').write_text('[pytest]\nmarkers =\n    live: network test\n', encoding='utf-8')
        (self.root / 'requirements.txt').write_text('pytest==' + importlib.metadata.version('pytest') + '\n', encoding='utf-8')
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.commit()
        # Only fixture location and venv admission are substituted; inspect is real.
        for name, value in (('__file__', str(self.root / 'ops' / 'offline_suite.py')), ('_venv', lambda: True)):
            p = patch.object(suite, name, value)
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], capture_output=True, check=True, timeout=30).stdout.decode().strip()

    def commit(self):
        self.git('add', '.')
        self.git('-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
        self.sha = self.git('rev-parse', 'HEAD')

    def run_fixture(self):
        return suite.run(self.root, self.sha, self.dest, isolated=True, timeout=60)

    def test_real_preflight_and_two_subprocesses(self):
        before = inspect(self.root, self.sha)
        self.assertTrue(before['source_ok'])
        self.assertTrue(before['dependencies_ok'])
        report = self.run_fixture()
        self.assertEqual(report['status'], 'OFFLINE_SUITES_PASSED_NOT_AUTHORIZED')
        self.assertTrue(report['source_unchanged'])
        self.assertTrue(report['dependencies_verified_after_run'])
        self.assertEqual([r['passed'] for r in report['suites']], [1, 1])
        self.assertFalse(report['deployment_authorized'])

    def test_real_dependency_mismatch_blocks_before_output(self):
        (self.root / 'requirements.txt').write_text('pytest==0.0.0\n', encoding='utf-8')
        self.commit()
        self.assertTrue(inspect(self.root, self.sha)['source_ok'])
        self.assertFalse(inspect(self.root, self.sha)['dependencies_ok'])
        with self.assertRaises(ValueError):
            self.run_fixture()
        self.assertFalse(self.dest.exists())

    def test_real_source_mutation_stops_following_suite(self):
        (self.root / 'tests' / 'test_sample.py').write_text(
            'from pathlib import Path\ndef test_mutate():\n'
            '    Path("requirements.txt").write_text("pytest==0.0.0\\n")\n', encoding='utf-8')
        self.commit()
        report = self.run_fixture()
        self.assertEqual(report['suites'][0]['status'], 'PASSED')
        self.assertEqual(report['suites'][1]['status'], 'NOT_RUN_SOURCE_OR_ENV_CHANGED')
        self.assertFalse(report['source_unchanged'])
        self.assertFalse(report['dependencies_verified_after_run'])
        self.assertFalse((self.dest / 'ops.log').exists())

    def test_integrity_failure_latched_even_if_later_recheck_would_pass(self):
        actual_precheck = suite._precheck
        calls = []
        def fail_once(root, sha):
            calls.append(sha)
            if len(calls) == 2:
                raise ValueError('fixture transient integrity failure')
            return actual_precheck(root, sha)
        with patch.object(suite, '_precheck', side_effect=fail_once):
            report = self.run_fixture()
        self.assertEqual(len(calls), 2)
        self.assertEqual([r['status'] for r in report['suites']],
                         ['NOT_RUN_SOURCE_OR_ENV_CHANGED', 'NOT_RUN_AFTER_INTEGRITY_FAILURE'])
        self.assertEqual(report['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertFalse((self.dest / 'ops.log').exists())


if __name__ == '__main__':
    unittest.main()
