import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import offline_suite as suite


class SuiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'checkout'
        self.root.mkdir()
        self.dest = self.base / 'reports'
        for name in suite.SUITES:
            (self.root / name).mkdir()
            (self.root / name / 'test_ok.py').write_text('def test_ok():\n    assert True\n')
        (self.root / 'pytest.ini').write_text('[pytest]\nmarkers =\n    live: network test\n')
        p = patch.object(suite, '_precheck')
        self.precheck = p.start()
        self.addCleanup(p.stop)
        p = patch.object(suite, 'inspect', return_value={'source_ok': True, 'dependencies_ok': True})
        self.inspect = p.start()
        self.addCleanup(p.stop)

    def run_suite(self):
        return suite.run(self.root, 'a' * 40, self.dest, isolated=True, timeout=60)

    def test_real_pytest_two_suites_skip_and_live_exclusion(self):
        (self.root / 'tests/test_skip.py').write_text('import pytest\n@pytest.mark.skip\ndef test_skip(): pass\n')
        (self.root / 'tests/test_live_sources.py').write_text('raise RuntimeError("must not import")\n')
        (self.root / 'ops/test_marked.py').write_text('import pytest\n@pytest.mark.live\ndef test_live(): assert False\n')
        r = self.run_suite()
        self.assertEqual(r['status'], 'OFFLINE_SUITES_PASSED_NOT_AUTHORIZED')
        self.assertEqual([(x['passed'], x['skipped']) for x in r['suites']], [(1, 1), (1, 0)])
        self.assertTrue(r['dependencies_verified_after_run'])
        self.assertFalse(r['network_isolation_verified'])
        self.assertFalse(r['deployment_authorized'])
        self.assertFalse((self.dest / 'INCOMPLETE').exists())

    def test_real_failure_not_green(self):
        (self.root / 'ops/test_fail.py').write_text('def test_fail(): assert False\n')
        r = self.run_suite()
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertEqual(r['suites'][1]['failed'], 1)
        self.assertNotEqual(r['suites'][1]['exit_code'], 0)

    def test_real_environment_clean(self):
        (self.root / 'tests/test_env.py').write_text(
            'import os\ndef test_env():\n'
            '    assert "FAKE_PROVIDER_KEY" not in os.environ\n'
            '    assert "PYTEST_ADDOPTS" not in os.environ\n'
            '    assert os.environ["TTAUTO_LIVE"] == "0"\n'
            '    assert os.environ["TTAUTO_DB_ROLE"] == "test"\n')
        with patch.dict(os.environ, {'FAKE_PROVIDER_KEY': 'fixture', 'PYTEST_ADDOPTS': '--collect-only'}):
            r = self.run_suite()
        self.assertEqual(r['suites'][0]['passed'], 2)

    def test_no_isolation_no_execution(self):
        with self.assertRaises(ValueError):
            suite.run(self.root, 'a' * 40, self.dest)
        self.precheck.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_failed_precheck_no_output(self):
        self.precheck.side_effect = ValueError('blocked')
        with self.assertRaises(ValueError):
            self.run_suite()
        self.assertFalse(self.dest.exists())

    def test_existing_target_preserved(self):
        self.dest.mkdir()
        with self.assertRaises(ValueError):
            self.run_suite()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_timeout_stops_next_suite(self):
        with patch.object(suite.subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 1)) as run:
            r = self.run_suite()
        self.assertEqual(run.call_count, 1)
        self.assertEqual([x['status'] for x in r['suites']], ['TIMEOUT', 'NOT_RUN_AFTER_TIMEOUT'])
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')

    def test_source_change_blocks_green(self):
        self.inspect.return_value = {'source_ok': False, 'dependencies_ok': True}
        r = self.run_suite()
        self.assertFalse(r['source_unchanged'])
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')

    def test_final_dependency_change_blocks_green(self):
        self.inspect.return_value = {'source_ok': True, 'dependencies_ok': False}
        r = self.run_suite()
        self.assertTrue(r['source_unchanged'])
        self.assertEqual([x['status'] for x in r['suites']], ['PASSED', 'PASSED'])
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertFalse(r['dependencies_verified_after_run'])

    def test_final_missing_dependency_evidence_blocks_green(self):
        self.inspect.return_value = {'source_ok': True}
        r = self.run_suite()
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertFalse(r['dependencies_verified_after_run'])

    def test_final_inspection_failure_blocks_green(self):
        self.inspect.side_effect = OSError('fixture unavailable')
        r = self.run_suite()
        self.assertEqual(r['status'], 'OFFLINE_SUITES_NOT_PASSED')
        self.assertFalse(r['source_unchanged'])
        self.assertFalse(r['dependencies_verified_after_run'])

    def test_empty_and_invalid_xml(self):
        xml = self.base / 'test.xml'
        xml.write_text('<testsuites/>')
        self.assertEqual(suite._counts(xml)['passed'], 0)
        xml.write_text('<testcase/>')
        with self.assertRaises(ValueError):
            suite._counts(xml)


if __name__ == '__main__':
    unittest.main()
