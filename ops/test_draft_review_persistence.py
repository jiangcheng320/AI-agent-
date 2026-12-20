"""Offline draft/second-opinion/audit integration; not a publishing test."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from content_quality.audit_recorder import AuditRecorder
from content_quality.independent_reviewer import SecondReviewer
from content_quality.models import (CheckResult, QualityScore, ReviewDecision,
                                    ReviewRecord, ScoreItem, compute_content_hash)
from content_quality.orchestrator import ReviewOrchestrator, _resolve_second_review
from ttauto.writer import ARTICLE
from ttauto.writer.model_client import ModelInvalidResponse
from ttauto.writer.service import draft_from_payload, extract_json_object


class MockReviewClient:
    spec = NS(model='review-model', provider='fixture')

    def __init__(self, raw):
        self.raw = raw

    def chat(self, system, prompt, *, json_mode):
        return NS(text=self.raw, usage={}, latency_ms=0)


class DraftReviewPersistenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rec = AuditRecorder(Path(tmp.name) / 'review')
        self.cid = 'fixture-work'
        self.raw = json.dumps({'title': '公交信息', 'body': '公交站设有座椅。',
                               'facts': [{'claim': '座椅', 'evidence': '测试证据'}]}, ensure_ascii=False)

    def draft(self, raw=None):
        return draft_from_payload(ARTICLE, extract_json_object(self.raw if raw is None else raw),
                                  topic={}, model_label='fixture/writer-model')

    def record(self, draft, verdict='{"independent_verdict":"PASS"}'):
        sha = compute_content_hash(draft)
        ctx = NS(content_type=draft.content_type, title=draft.title, body=draft.body,
                 draft=draft, topic={}, assets=[], media_required=False)
        sec = SecondReviewer(MockReviewClient(verdict), generator_model='writer-model',
                             generator_provider='fixture').review(ctx)
        results = {name: CheckResult.ok(name) for name in ('source_verifier', 'fact_checker',
                   'originality_checker', 'policy_checker', 'media_checker', 'license_checker')}
        results['independent_reviewer'] = sec
        score = QualityScore(items=[ScoreItem('fixture', 'fixture', 100, 95)])
        decision = _resolve_second_review(ReviewDecision('PASS'), results, score,
                                          high_risk=False, revision_round=0, pass_min=90)
        record = ReviewRecord(self.cid, draft.content_type, 1, sha,
                              review_time='2026-12-17T09:00:00+08:00')
        ReviewOrchestrator._fill_record(record, results, score, decision,
                                        sec.data, NS(calls=[]))
        record.completed = True
        path = ReviewOrchestrator._persist(NS(recorder=self.rec), record)
        return record, Path(path)

    def matching(self, draft):
        return self.rec.latest_matching(self.cid, compute_content_hash(draft))

    def test_clean_fixture_round_trip(self):
        draft = self.draft()
        record, path = self.record(draft)
        stored = self.matching(draft)
        self.assertTrue(record.releases)
        self.assertEqual(stored, json.loads(path.read_text(encoding='utf-8')))
        self.assertEqual(stored['content_sha256'], compute_content_hash(draft))
        self.assertEqual(stored['checks'][-1]['status'], 'PASS')
        self.assertTrue(stored['reviewer_results']['simulated'])
        self.assertEqual(len(self.rec.index_entries()), 1)

    def test_later_rejection_supersedes_pass_without_overwrite(self):
        draft = self.draft()
        _, first = self.record(draft)
        old = first.read_bytes()
        record, _ = self.record(draft, '{"independent_verdict":"REJECT"}')
        self.assertFalse(record.releases)
        self.assertEqual(self.matching(draft)['version'], 2)
        self.assertEqual(self.matching(draft)['final_decision'], 'REJECT')
        self.assertTrue(self.matching(draft)['blocking_reasons'])
        self.assertEqual(first.read_bytes(), old)

    def test_pending_second_opinion_persists_nonpass(self):
        draft = self.draft()
        record, _ = self.record(draft, '{"independent_verdict":"NEEDS_HUMAN"}')
        self.assertFalse(record.releases)
        self.assertEqual(self.matching(draft)['final_decision'], 'FAIL_CLOSED')
        self.assertTrue(self.matching(draft)['blocking_reasons'])

    def test_conflicting_raw_verdict_persists_blocked(self):
        draft = self.draft()
        record, _ = self.record(draft, '{"independent_verdict":"REJECT","independent_verdict":"PASS"}')
        self.assertFalse(record.releases)
        self.assertEqual(self.matching(draft)['final_decision'], 'BLOCKED')
        self.assertEqual(self.matching(draft)['checks'][-1]['status'], 'ERROR')

    def test_content_change_requires_new_matching_record(self):
        draft = self.draft()
        _, first = self.record(draft)
        old = first.read_bytes()
        draft.facts[0]['evidence'] = '修改后的测试证据'
        self.assertIsNone(self.matching(draft))
        record, _ = self.record(draft)
        self.assertEqual(record.version, 1)
        self.assertEqual(self.matching(draft)['content_sha256'], compute_content_hash(draft))
        self.assertEqual(first.read_bytes(), old)

    def test_malformed_generated_payload_not_converted(self):
        with self.assertRaises(ModelInvalidResponse):
            self.draft('{"title":"公交信息","body":"正文。","facts":["无结构的事实"]}')
        self.assertEqual(self.rec.index_entries(), [])

    def test_damaged_latest_record_cannot_restore_earlier_pass(self):
        draft = self.draft()
        self.record(draft)
        _, latest = self.record(draft, '{"independent_verdict":"REJECT"}')
        latest.write_text('{', encoding='utf-8')
        self.assertIsNone(self.matching(draft))


if __name__ == '__main__':
    unittest.main()
