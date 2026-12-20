"""Real queue, audit files and trusted gate. No platform or model requests."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from content_quality.audit_recorder import AuditRecorder
from content_quality.models import ReviewRecord, compute_content_hash
from content_quality.release_gate import ReleaseGate, _DictDraft
from content_quality.task_review_binding import bind_review
from ttauto import db_guard
from ttauto.queue import TaskQueue
from ttauto.queue.content_revision import TaskRevisionError


class TaskReviewBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "tasks.db"
        db_guard.mark_as_test(db)
        self.q = TaskQueue(db).init_db()
        self.addCleanup(self.q.close)
        self.rec = AuditRecorder(self.root / "audit")
        self.tid = "task-144"
        self.kind = "micro_post"
        self.content = dict(content_type=self.kind, title="公交", body="车站设有座椅。")
        self.sha = compute_content_hash(_DictDraft(self.content))
        self.q.create_task(task_id=self.tid, task_type="news", dedup_key="sample")
        # Seed SELECTED to isolate the generation, audit and release boundaries.
        self.q.conn.execute("UPDATE tasks SET status='SELECTED'")
        self.source = self.q.get_content_revision(self.tid)
        self.gate = ReleaseGate(self.rec, task_queue=self.q)
        self.outcome = self.audit()

    def audit(self):
        record = ReviewRecord(self.tid, self.kind, 1, self.sha, completed=True,
                              review_time="2026-12-18T09:00:00+08:00",
                              input_revision_id=self.source.revision_id, final_decision="PASS")
        entry = self.rec.write(record)
        return SimpleNamespace(record=record, sha256=self.sha, releases=True, audit_path=entry.path)

    def save(self):
        return self.q.update_status(self.tid, "CONTENT_GENERATED", content_type=self.kind,
                                    payload={"content": self.content},
                                    expected_revision=self.source).committed_revision

    def ready(self, bind=True):
        target = self.save()
        if bind:
            bind_review(self.rec, self.q, self.source, target, self.outcome)
        self.q.update_status(self.tid, "QUALITY_PASSED")
        self.q.update_status(self.tid, "READY")
        return target

    def check(self):
        # Independent qualification and attestation policy fixtures only.
        with patch.object(self.gate, "_final_evidence_review", return_value=[]), \
             patch("content_quality.topic_qualification.gate_checks_for_task", return_value=[]), \
             patch("content_quality.algorithm_boundary.gate_checks_for_publish", return_value=[]):
            return self.gate.check_by_task_id(self.tid)

    def test_current_commit_survives_restart(self):
        target = self.ready()
        with TaskQueue(self.q.db_path, read_only=True) as reopened:
            self.gate.task_queue = reopened
            self.gate.recorder = AuditRecorder(self.rec.root)
            result = self.check()
            self.assertTrue(result.ok, result.reasons)
            self.assertTrue(result.trusted)
            self.assertEqual(target, reopened.get_content_revision(self.tid))

    def test_aba_before_commit_rolls_back_draft(self):
        self.q.conn.execute("UPDATE tasks SET title='new'")
        self.q.conn.execute("UPDATE tasks SET title=NULL")
        with self.assertRaises(TaskRevisionError):
            self.save()
        task = self.q.get_task(self.tid)
        self.assertEqual(task.status, "SELECTED")
        self.assertNotIn("content", task.payload)

    def test_aba_after_commit_invalidates_pass(self):
        self.ready()
        for body in ("new", self.content["body"]):
            self.q.update_status(self.tid, "READY", payload={"content": {"body": body}})
        self.assertIsNotNone(self.rec.latest_matching(self.tid, self.sha))
        self.assertIn("task_revision_bound", self.check().failed_check_names())

    def test_source_change_without_visible_draft_change(self):
        self.ready()
        self.q.conn.execute("UPDATE tasks SET source_url='https://example.invalid/new'")
        self.assertFalse(self.check().ok)

    def test_unbound_pass_cannot_be_self_reported(self):
        target = self.ready(False)
        self.q.update_status(self.tid, "READY", payload={"review": {"revision_id": target.revision_id}})
        self.assertIn("task_revision_bound", self.check().failed_check_names())

    def test_newer_audit_requires_new_binding(self):
        self.ready()
        self.audit()
        self.assertFalse(self.check().ok)

    def test_commit_must_match_reviewed_draft(self):
        self.content["body"] = "changed before save"
        with self.assertRaises(ValueError):
            bind_review(self.rec, self.q, self.source, self.save(), self.outcome)

    def test_stale_target_cannot_be_bound(self):
        target = self.save()
        self.q.conn.execute("UPDATE tasks SET title='changed'")
        with self.assertRaises(ValueError):
            bind_review(self.rec, self.q, self.source, target, self.outcome)

    def test_receipt_is_exclusive_and_corruption_blocks(self):
        target = self.save()
        bind_review(self.rec, self.q, self.source, target, self.outcome)
        with self.assertRaises(FileExistsError):
            bind_review(self.rec, self.q, self.source, target, self.outcome)
        self.q.update_status(self.tid, "QUALITY_PASSED")
        self.q.update_status(self.tid, "READY")
        marker, = (self.rec.root / self.tid).glob(".binding-*")
        marker.write_bytes(b"broken")
        self.assertFalse(self.check().ok)

    def test_aba_during_second_audit_read_is_detected(self):
        self.ready()
        reads = []
        original = self.rec.latest_matching
        def read(*args):
            reads.append(1)
            if len(reads) == 2:
                self.q.conn.execute("UPDATE tasks SET title='changed'")
                self.q.conn.execute("UPDATE tasks SET title=NULL")
            return original(*args)
        with patch.object(self.rec, "latest_matching", side_effect=read):
            result = self.check()
        self.assertEqual(len(reads), 2)
        self.assertIn("task_revision_stable", result.failed_check_names())
        self.assertFalse(result.ok)

    def test_unavailable_version_store_fails_closed(self):
        self.ready()
        with patch.object(self.q, "get_content_revision", side_effect=ValueError("broken")):
            self.assertFalse(self.check().ok)

    def test_orchestrator_persists_input_and_binds_final_record(self):
        from content_quality import ReviewContext, ReviewOrchestrator
        from content_quality.models import CheckResult, QualityScore, ScoreItem
        ctx = ReviewContext(self.tid, self.kind, 1, _DictDraft(self.content),
                            input_revision_id=self.source.revision_id)
        orch = ReviewOrchestrator(recorder=self.rec)
        results = {name: CheckResult(checker=name, status="PASS") for name in (
            "source_verifier", "fact_checker", "originality_checker", "policy_checker",
            "media_checker", "license_checker")}
        score = QualityScore([ScoreItem("sample", "fixture", 100, 100, basis="fixture")])
        with patch.object(orch, "_ruleset", return_value=SimpleNamespace(version="test")), \
             patch.object(orch, "_run_checks", return_value=results), \
             patch("content_quality.quality_scorer.score", return_value=score):
            self.outcome = orch.review(ctx)
        self.assertTrue(self.outcome.releases, self.outcome.decision)
        self.assertEqual(self.outcome.record.version, 2)
        self.ready()
        self.assertTrue(self.check().ok)

    def test_cannot_rebind_old_outcome_to_restored_material(self):
        self.save()
        self.q.conn.execute("UPDATE tasks SET title='changed'")
        self.q.conn.execute("UPDATE tasks SET title=NULL")
        restored = self.q.get_content_revision(self.tid)
        with self.assertRaises(ValueError):
            bind_review(self.rec, self.q, self.source, restored, self.outcome)

    def test_pipeline_saves_bound_micro_post(self):
        from content_quality import ReviewOrchestrator
        from content_quality.models import CheckResult, QualityScore, ScoreItem
        from ttauto.pipeline import ContentPipeline
        from ttauto.queue import evidence
        from unittest.mock import Mock
        draft = _DictDraft(self.content)
        draft.to_dict = lambda: dict(self.content)
        fields = dict.fromkeys(("status model_status model provider model_source prompt_version "
                                "generated_at trend_id source_url error_type error").split(), "fixture")
        gen = SimpleNamespace(**fields, ok=True, draft=draft, latency_ms=0, usage={}, material={})
        generator = Mock()
        generator.generate.return_value = gen
        config = SimpleNamespace(app=SimpleNamespace(timezone="Asia/Shanghai", mode="dry_run"),
                                 llm=SimpleNamespace())
        orch = ReviewOrchestrator(recorder=self.rec)
        pipeline = ContentPipeline(config, self.q, generator, review=orch)
        results = {name: CheckResult(checker=name, status="PASS") for name in (
            "source_verifier", "fact_checker", "originality_checker", "policy_checker",
            "media_checker", "license_checker")}
        validation = SimpleNamespace(errors=[], warnings=[], to_dict=lambda: {})
        score = QualityScore([ScoreItem("sample", "fixture", 100, 100, basis="fixture")])
        with patch("ttauto.pipeline.topic_review.ensure_pass"), \
             patch("ttauto.pipeline._build_vision_backend", return_value=None), \
             patch("ttauto.pipeline.load_review_history", return_value=([], False)), \
             patch("ttauto.pipeline.validate_generated_content", return_value=validation), \
             patch.object(evidence, "attach_to_topic", side_effect=lambda q, t: t), \
             patch.object(evidence, "verify", return_value={}), \
             patch.object(orch, "_ruleset", return_value=SimpleNamespace(version="test")), \
             patch.object(orch, "_run_checks", return_value=results), \
             patch("content_quality.quality_scorer.score", return_value=score):
            outcome = pipeline.run_for_task(self.tid, self.kind)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertEqual(self.q.get_task(self.tid).status, "READY")
        self.assertTrue(self.check().ok)
