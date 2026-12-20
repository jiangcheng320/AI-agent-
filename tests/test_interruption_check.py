import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ttauto.reports.interruption import save_interruption_audit
from ttauto.reports import interruption_check as check


class InterruptionCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / 'interruption-audit'

    def save(self, event='OWNERSHIP_LOST'):
        return save_interruption_audit({'run_id': 'run-1', 'model_calls': 1,
                                        'outcomes': [], 'real_publish_executed': False},
                                       event=event, report_dir=self.base)

    def inspect(self):
        result = check.inspect_interruptions(self.base)
        self.assertEqual(result['entry_count'], result['valid_count'] +
                         result['invalid_count'] + result['incomplete_count'])
        self.assertEqual(result['valid_count'], sum(result['event_counts'].values()))
        self.assertTrue(result['read_only'])
        for key in ('atomic_snapshot', 'authenticity_verified', 'publish_authorized', 'repair_authorized'):
            self.assertIs(result[key], False)
        return result

    def test_writer_round_trip_and_no_mutation(self):
        paths = [self.save(event) for event in ('LOCK_REFUSED', 'OWNERSHIP_LOST',
                 'SUMMARY_NOT_COMMITTED', 'PROCESS_INTERRUPTED')]
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
        result = self.inspect()
        self.assertEqual(result['valid_count'], 4)
        self.assertEqual(list(result['event_counts'].values()), [1, 1, 1, 1])
        self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths])

    def test_missing_root_distinct_from_empty(self):
        with self.assertRaises(FileNotFoundError):
            self.inspect()
        self.assertFalse(self.root.exists())
        self.root.mkdir()
        self.assertEqual(self.inspect()['entry_count'], 0)

    def test_mixed_incomplete_and_corrupt(self):
        self.save()
        damaged = self.save()
        damaged.write_text('{', encoding='utf-8')
        (self.root / 'event-in-progress').mkdir()
        result = self.inspect()
        self.assertEqual((result['valid_count'], result['invalid_count'],
                          result['incomplete_count']), (1, 1, 1))
        self.assertEqual(damaged.read_text(encoding='utf-8'), '{')

    def test_duplicate_keys_and_nonfinite(self):
        p = self.save()
        text = p.read_text(encoding='utf-8')
        p.write_text(text.replace('{', '{"schema":"scheduler-interruption-v1",', 1), encoding='utf-8')
        self.assertEqual(self.inspect()['invalid_count'], 1)
        p.write_text(text.replace('"pipeline_attempts": 1', '"pipeline_attempts": NaN'), encoding='utf-8')
        self.assertEqual(self.inspect()['invalid_count'], 1)

    def test_invalid_fields_and_authority_claims(self):
        p = self.save()
        original = json.loads(p.read_text(encoding='utf-8'))
        for key, value in [('schema', 'other'), ('event', []), ('run_id', '../escape'),
                           ('recorded_at', '2026-12-18T01:00:00'), ('pipeline_attempts', True),
                           ('returned_outcomes', -1), ('real_publish_executed', 0),
                           ('daily_update_authorized_by_audit', True),
                           ('shared_summary_verified_by_audit', 0), ('extra', 'secret')]:
            with self.subTest(key=key):
                p.write_text(json.dumps(dict(original, **{key: value})), encoding='utf-8')
                self.assertEqual(self.inspect()['invalid_count'], 1)

    def test_unknown_values_are_valid(self):
        save_interruption_audit({'run_id': 'unknown'}, event='LOCK_REFUSED', report_dir=self.base)
        self.assertEqual(self.inspect()['valid_count'], 1)

    def test_oversized_event_and_entry_limit(self):
        p = self.save()
        p.write_bytes(b' ' * (check.MAX_EVENT_BYTES + 1))
        self.assertEqual(self.inspect()['invalid_count'], 1)
        self.save()
        with patch.object(check, 'MAX_ENTRIES', 1), self.assertRaises(ValueError):
            self.inspect()

    def test_reject_leaf_symlinks(self):
        p = self.save()
        outside = self.base / 'outside.json'
        outside.write_bytes(p.read_bytes())
        p.unlink()
        try:
            p.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        (self.root / 'event-linked').symlink_to(p.parent, target_is_directory=True)
        self.assertEqual(self.inspect()['invalid_count'], 2)

    def test_cli_codes(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(check.main([str(self.base)]), 2)
            self.save()
            self.assertEqual(check.main([str(self.base)]), 0)
            (self.root / 'event-pending').mkdir()
            self.assertEqual(check.main([str(self.base)]), 1)

    def test_unexpected_entries_are_not_silently_ignored(self):
        self.save()
        (self.root / 'unexpected.txt').write_text('unknown', encoding='utf-8')
        self.assertEqual(self.inspect()['invalid_count'], 1)


if __name__ == '__main__':
    unittest.main()
