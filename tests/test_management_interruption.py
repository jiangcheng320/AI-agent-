"""Actual audit files to validated management projection."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.management_interruption import interruption_section, interruption_view
from ttauto.reports.interruption import save_interruption_audit


class ManagementInterruptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = self.root / 'interruption-audit'

    def save(self, event='OWNERSHIP_LOST'):
        return save_interruption_audit({'run_id': 'private-run', 'model_calls': 1},
                                       event=event, report_dir=self.root)

    def test_real_files_counts_and_alerts(self):
        p = self.save()
        damaged = self.save()
        damaged.write_text('{', encoding='utf-8')
        (self.audit / 'event-pending').mkdir()
        before = p.read_bytes(), p.stat().st_mtime_ns, damaged.read_bytes()
        section = interruption_section(self.root)
        data, alerts = interruption_view(json.loads(json.dumps(section)))
        self.assertEqual([data[key] for key in ('entry_count', 'valid_count', 'invalid_count', 'incomplete_count')], [3, 1, 1, 1])
        self.assertEqual(data['event_counts']['OWNERSHIP_LOST'], 1)
        self.assertEqual(alerts, ['INTERRUPTION_EVENTS_RECORDED', 'INTERRUPTION_RECORD_INVALID', 'INTERRUPTION_RECORD_INCOMPLETE'])
        self.assertNotIn('private-run', json.dumps(section))
        self.assertEqual(before, (p.read_bytes(), p.stat().st_mtime_ns, damaged.read_bytes()))

    def test_missing_directory_is_unknown_not_zero(self):
        data, alerts = interruption_view(interruption_section(self.root))
        self.assertIsNone(data)
        self.assertEqual(alerts, ['INTERRUPTION_AUDIT_UNAVAILABLE'])
        self.assertFalse(self.audit.exists())

    def test_empty_directory_does_not_verify_health(self):
        self.audit.mkdir()
        data, alerts = interruption_view(interruption_section(self.root))
        self.assertEqual(data['entry_count'], 0)
        self.assertEqual(alerts, [])
        for key in ('authenticity_verified', 'atomic_snapshot', 'publish_authorized', 'repair_authorized'):
            self.assertIs(data[key], False)

    def test_invalid_saved_counts_and_permissions(self):
        self.save()
        original = interruption_section(self.root)
        for key, value in [('valid_count', True), ('entry_count', 2), ('invalid_count', -1),
                           ('entry_count', 10001), ('read_only', 1), ('atomic_snapshot', True),
                           ('publish_authorized', True), ('authenticity_verified', True),
                           ('repair_authorized', 0), ('event_counts', {'OWNERSHIP_LOST': 1})]:
            with self.subTest(key=key):
                section = json.loads(json.dumps(original))
                section['data'][key] = value
                self.assertEqual(interruption_view(section), (None, ['INTERRUPTION_AUDIT_UNAVAILABLE']))
        original['data']['event_counts']['OWNERSHIP_LOST'] = 0
        self.assertEqual(interruption_view(original), (None, ['INTERRUPTION_AUDIT_UNAVAILABLE']))

    def test_extra_data_not_forwarded(self):
        self.save()
        section = interruption_section(self.root)
        section['data']['path'] = 'private-path'
        data, _ = interruption_view(section)
        self.assertNotIn('path', data)

    def test_scan_limit_failure_does_not_return_partial_counts(self):
        self.save()
        self.save()
        with patch('ttauto.reports.interruption_check.MAX_ENTRIES', 1):
            self.assertEqual(interruption_section(self.root), {'status': 'UNAVAILABLE_OR_INVALID', 'data': None})


if __name__ == '__main__':
    unittest.main()
