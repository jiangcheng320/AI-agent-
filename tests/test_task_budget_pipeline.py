"""A historical sports task through actual scheduler/pipeline with fixture-only spend."""
from contextlib import closing
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import patch

import requests

import test_sports_replay as sports
from ttauto import db_guard
from ttauto.drafts import export_ready_drafts
from ttauto.queue import TaskQueue
from ttauto.queue.requeue import requeue_failed
from ttauto.scheduler.runner import DailyRunner
from ttauto.spend_budget import initialize, snapshot
from ttauto.spend_evidence import settle_from_evidence
from ttauto.spend_costs import period_costs
from ttauto.writer.budgeted_client import OfflineTaskBudget
from ttauto.writer.model_client import MockModelClient, ModelBudgetBlocked
from ttauto.writer.service import ContentGenerationService
from content_quality.release_gate import ReleaseGate


class TaskBudgetPipelineTests(unittest.TestCase):
    def setUp(self):
        self.fixture = f = sports.SportsReplayTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.args = f.root / "budget.db", "fixture", "sports"
        db_guard.mark_as_test(self.args[0])
        initialize(*self.args, 100)
        self.objects = f.root / "bills"
        self.objects.mkdir()
        self.client = MockModelClient([sports.SAMPLE])
        self.generator = ContentGenerationService(self.client)
        self.options = dict(endpoint="http://127.0.0.1:12345/v1/chat/completions",
                            path=self.args[0], account_id=self.args[1], envelope_id=self.args[2],
                            model="fixture-writer", bound_fen=20, review_model="fixture-review",
                            review_bound_fen=10, authorized=True)
        self.requests = []
        self.fail = False
        self.sample = sports.SAMPLE
        transport = patch("requests.Session.post", side_effect=self.transport)
        transport.start()
        self.addCleanup(transport.stop)

    @property
    def tid(self):
        return self.fixture.task.task_id

    def rows(self):
        with closing(sqlite3.connect(self.args[0])) as db:
            return db.execute("SELECT attempt_id,provider,state,bound_fen FROM attempts ORDER BY rowid").fetchall()

    def transport(self, url, *, headers, json, timeout, allow_redirects):
        self.assertEqual(url, self.options["endpoint"])
        self.assertEqual(headers["Authorization"], "Bearer offline-fixture-key")
        self.assertFalse(allow_redirects)
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)
        revision = self.fixture.q.get_content_revision(self.tid)
        self.assertEqual(revision.content_type, "micro_post")
        model = json["model"]
        stage = "generate" if model == "fixture-writer" else "review"
        self.assertEqual(self.rows()[-1][0], revision.attempt_id(stage))
        self.requests.append((stage, revision))
        if self.fail:
            raise requests.ConnectionError("fixture disconnect")
        content = self.sample if stage == "generate" else {
            "independent_verdict": "PASS", "issues": [], "unsupported_claims": [],
            "title_body_consistent": True}
        response = requests.Response()
        response.status_code = 200
        import json as codec
        response._content = codec.dumps(dict(model=model,
            choices=[dict(message=dict(content=codec.dumps(content, ensure_ascii=False)))],
            usage=dict(total_tokens=20))).encode()
        return response

    def budget(self, **changes):
        return OfflineTaskBudget(**dict(self.options, **changes))

    def runner(self, **changes):
        f = self.fixture
        runner = DailyRunner(f.cfg, f.q, self.generator, media_registry=f.registry,
                             media_service=f.media, offline_budget=self.budget(**changes))
        runner.pipeline.now = f.clock.isoformat()
        return runner

    def run_one(self, runner, **kwargs):
        report = runner.run_once(**{**dict(collect=False, content_types=["micro_post"], max_calls=1,
                                       max_tasks=1, eligible_only=True), **kwargs})
        self.assertEqual(self.client.calls, [])
        self.assertFalse(report.real_publish_executed)
        return report

    def settle_fixture_bill(self, stage, revision, amount):
        attempt = revision.attempt_id(stage)
        doc = dict(schema="spend-bill-v1", currency="CNY", account_id=self.args[1],
                   envelope_id=self.args[2], attempt_id=attempt, provider="offline-loopback",
                   bill_id="fixture-" + stage, actual_fen=amount, accounting_date="2026-11-22")
        raw = json.dumps(doc).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (self.objects / digest).write_bytes(raw)
        settle_from_evidence(self.args[0], self.objects, *self.args[1:], attempt, digest)

    def test_actual_pipeline_binds_pre_generation_revision_and_cost(self):
        f = self.fixture
        initial = f.q.get_content_revision(self.tid)
        self.assertFalse(initial.content_type)
        runner = self.runner()
        report = self.run_one(runner)
        self.assertFalse(report.aborted, report.abort_reason)
        task = f.q.get_task(self.tid)
        self.assertEqual(task.status, "READY", report.outcomes)
        self.assertEqual(report.generated_ok, 1)
        self.assertEqual(len(self.requests), 1)
        stage, typed = self.requests[0]
        self.assertEqual(stage, "generate")
        self.assertGreater(typed.ordinal, initial.ordinal)
        self.assertNotEqual(typed.revision_id, initial.revision_id)
        self.assertEqual(self.rows(), [(typed.attempt_id("generate"), "offline-loopback", "UNKNOWN", 20)])
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)
        gate = ReleaseGate(runner.review_orchestrator.recorder, task_queue=f.q,
                           media_registry=f.registry, require_media_types=f.cfg.media.require_media_for)
        from content_quality import seal_key
        seal_key.load(force=True)
        export = export_ready_drafts(f.q, f.root / "export", gate=gate)
        self.assertEqual(export["count"], 1)
        self.assertFalse(export["real_publish_executed"])

        # Independent test evidence, not the generation response: charge
        # becomes known only when the existing settlement path is called.
        self.settle_fixture_bill(stage, typed, 12)
        costs, inventory = period_costs(self.args[0], f.cfg.database.path, self.objects,
            account="fixture", envelope="sports", start="2026-11-22", end="2026-11-22", links={})
        self.assertEqual(inventory["included_declared_cost_fen"], 12)
        self.assertEqual(costs[0]["task_id"], self.tid)
        self.assertEqual(inventory["records"][0]["task_identity"]["revision_id"], typed.revision_id)
        self.assertFalse(inventory["provider_billing_verified"])

    def test_unknown_generation_bill_blocks_required_second_model(self):
        f = self.fixture
        f.cfg.quality.second_review_policy = "always"
        report = self.run_one(self.runner())
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(report.generated_ok, 1)
        self.assertEqual([stage for stage, _ in self.requests], ["generate"])
        self.assertNotEqual(f.q.get_task(self.tid).status, "READY")
        self.assertIn("SECOND_REVIEW_BUDGET_BLOCKED", str(report.outcomes))
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(snapshot(*self.args)["blocked"])

    def test_confirmed_fixture_cost_allows_second_but_not_real_review(self):
        f = self.fixture
        f.cfg.quality.second_review_policy = "always"
        original = ContentGenerationService.generate
        def evaluate(*args, **kwargs):
            result = original(*args, **kwargs)
            stage, revision = self.requests[-1]
            self.assertTrue(result.ok)
            self.settle_fixture_bill(stage, revision, 12)
            return result
        runner = self.runner()
        with patch.object(ContentGenerationService, "generate", evaluate):
            report = self.run_one(runner)
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual([stage for stage, _ in self.requests], ["generate", "review"])
        typed = self.requests[0][1]
        self.assertEqual(self.requests[1][1], typed)
        self.assertEqual(self.rows(), [(typed.attempt_id("generate"), "offline-loopback", "SETTLED", 20),
                                      (typed.attempt_id("review"), "offline-loopback", "UNKNOWN", 10)])
        gate = ReleaseGate(runner.review_orchestrator.recorder, task_queue=f.q,
                           media_registry=f.registry, require_media_types=f.cfg.media.require_media_for)
        from content_quality import seal_key
        seal_key.load(force=True)
        exported = export_ready_drafts(f.q, f.root / "export", gate=gate)
        self.assertEqual(exported["count"], 0)
        # Fixture review must not be promoted to real independent review.
        files = list((f.root / "audit" / self.tid).glob("*.json"))
        records = [json.loads(x.read_text(encoding="utf-8")) for x in files]
        self.assertTrue(any(r.get("reviewer_results", {}).get("simulated") is True for r in records))

    def test_rule_based_revision_reruns_checks_without_extra_model_fee(self):
        f = self.fixture
        sentence = sports.SAMPLE["body"].split("。")[0] + "。"
        self.sample = dict(sports.SAMPLE, body=sports.SAMPLE["body"] + sentence)
        report = self.run_one(self.runner())
        self.assertFalse(report.aborted, report.abort_reason)
        self.assertEqual(report.generated_ok, 1)
        task = f.q.get_task(self.tid)
        self.assertEqual(task.status, "READY", report.outcomes)
        self.assertEqual(task.payload["content"]["body"].count(sentence), 1)
        self.assertGreaterEqual(task.payload["review"]["version"], 2)
        self.assertEqual([stage for stage, _ in self.requests], ["generate"])
        self.assertEqual(len(self.rows()), 1)

    def test_refusal_and_no_fallback(self):
        f = self.fixture
        denied = self.run_one(self.runner(authorized=False))
        self.assertTrue(denied.aborted)
        self.assertEqual(f.q.get_task(self.tid).status, "COLLECTED")
        report = self.run_one(self.runner(bound_fen=101))
        self.assertFalse(report.aborted)
        self.assertEqual(report.outcomes[0]["model_status"], "MODEL_BLOCKED")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.rows(), [])

    def test_restart_after_dispatch_refuses_repeat_even_after_settlement(self):
        f = self.fixture
        self.fail = True
        outcome = self.run_one(self.runner()).outcomes[0]
        self.assertEqual(outcome["model_status"], "MODEL_FAILED")
        self.assertEqual(len(self.rows()), 1)
        typed = self.requests[0][1]
        self.assertEqual(f.q.get_content_revision(self.tid), typed)
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)
        # Reopen the real persisted queue. Reuse the genuine selected input
        # identity; the existing client also refuses duplicate IDs settled later.
        with TaskQueue(f.cfg.database.path).init_db() as reopened:
            self.assertEqual(reopened.get_content_revision(self.tid), typed)
            # Existing controlled requeue, not a new revision or fake status.
            requeue_failed(reopened, self.tid, reason="fixture restart", operator="test")
            selected, persisted = reopened.bind_generation_type(self.tid, "micro_post", typed)
            self.assertEqual(persisted, typed)
            self.assertEqual(selected.status, "SELECTED")
            for settled in (False, True):
                if settled:
                    self.settle_fixture_bill("generate", typed, 12)
                client = self.budget().client_for(reopened, typed, "generate")
                with self.assertRaises(ModelBudgetBlocked):
                    client.chat("fixture", "fixture")
                self.assertEqual(len(self.requests), 1)
            with self.assertRaises(ValueError):
                reopened.bind_generation_type(self.tid, "article", typed)
            resumed = DailyRunner(f.cfg, reopened, self.generator, media_registry=f.registry,
                                  media_service=f.media, offline_budget=self.budget())
            resumed.pipeline.now = f.clock.isoformat()
            result = resumed.pipeline.run_for_task(self.tid, "micro_post", eligible_only=True)
            self.assertEqual(result.model_status, "MODEL_BLOCKED")
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(self.client.calls, [])

    def test_revised_input_cannot_dispatch_preconstructed_client(self):
        f = self.fixture
        runner = self.runner()
        # Obtain a legitimate typed identity without dispatching.
        self.assertTrue(runner.pipeline.review_topic(self.tid)["passed"])
        f.q.update_status(self.tid, "SELECTED")
        _, original = f.q.bind_generation_type(self.tid, "micro_post", f.q.get_content_revision(self.tid))
        client = self.budget().client_for(f.q, original, "generate")
        with f.q._tx() as db:
            db.execute("UPDATE tasks SET title='changed fixture title' WHERE task_id=?", (self.tid,))
        with self.assertRaises(ModelBudgetBlocked):
            client.chat("fixture", "fixture")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.rows(), [])

    def test_missing_test_marker_refuses_without_audit_or_model(self):
        f = self.fixture
        db_guard.marker_path(self.args[0]).unlink()
        audit = f.root / "must-not-create"
        f.cfg.quality.audit_dir = str(audit)
        report = self.run_one(self.runner())
        self.assertTrue(report.aborted)
        self.assertFalse(audit.exists())
        self.assertEqual(f.q.get_task(self.tid).status, "COLLECTED")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.rows(), [])

    def test_collection_and_other_types_refused_before_work(self):
        runner = self.runner()
        for args in (dict(collect=True, content_types=["micro_post"]),
                     dict(content_types=["article"]), dict(mode="publish", content_types=["micro_post"])):
            with self.subTest(args=args):
                report = runner.run_once(**args)
                self.assertTrue(report.aborted)
                self.assertFalse(report.real_publish_executed)
        self.assertEqual(self.fixture.q.get_task(self.tid).status, "COLLECTED")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
