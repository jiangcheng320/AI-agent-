"""Exercise the actual single-call route with an intercepted HTTPS transport."""
import json
import unittest
from unittest.mock import patch

import requests

import test_sports_replay
from test_sports_replay import SAMPLE
from ttauto import db_guard, spend_budget
from ttauto.single_model_trial import prepare, run_trial
from ttauto.writer.approved_client import ApprovedSingleTaskBudget, ENDPOINT
from ttauto.writer.model_client import ModelBudgetBlocked


class SingleModelTrialTests(unittest.TestCase):
    def setUp(self):
        f = test_sports_replay.SportsReplayTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.f = f
        self.rev = prepare(f.cfg, f.q, f.task.task_id)
        self.path = f.root / "trial.db"
        spend_budget.initialize(self.path, "a", "e", 25)
        db_guard.mark_as_test(self.path)
        self.receipts = f.root / "receipts"
        self.receipts.mkdir()

    def budget(self, **changes):
        args = dict(path=self.path, account="a", envelope="e", task_id=self.f.task.task_id,
                    revision_id=self.rev.revision_id, snapshot_sha256=self.rev.snapshot_sha256,
                    model="deepseek-flash", cap_fen=25, max_tokens=1024, api_key="test-only-key",
                    receipt_dir=self.receipts, approved=True, provider_cap_confirmed=True)
        return ApprovedSingleTaskBudget(**{**args, **changes})

    def test_single_request_and_real_review_export(self):
        calls = []
        def response(url, **kwargs):
            calls.append((url, kwargs))
            self.assertEqual(spend_budget.snapshot(self.path, "a", "e")["unknown_count"], 1)
            r = requests.Response()
            r.status_code = 200
            r._content = json.dumps({"id": "fixture-response", "choices":[{"message":{"content":json.dumps(SAMPLE)}}],
                                    "usage":{"prompt_tokens":100, "completion_tokens":50}}).encode()
            return r
        with patch("requests.Session.post", side_effect=response):
            result = run_trial(self.f.cfg, self.f.q, self.budget(), self.f.root / "export")
        self.assertEqual(len(calls), 1, result)
        self.assertEqual(calls[0][0], ENDPOINT)
        self.assertFalse(calls[0][1]["allow_redirects"])
        self.assertTrue(calls[0][1]["verify"])
        self.assertEqual(result["export"]["count"], 1, result)
        self.assertEqual(result["receipt"]["provider_response_id"], "fixture-response")
        self.assertIsNone(result["receipt"]["actual_fen"])
        self.assertFalse(result["real_publish_executed"])

    def test_approval_and_version_fail_before_network(self):
        with patch("requests.Session.post") as transport:
            for kw in ({"approved":False}, {"provider_cap_confirmed":False}, {"cap_fen":24},
                       {"model":"unknown"}):
                with self.assertRaises(ValueError):
                    self.budget(**kw)
            with self.assertRaises(ModelBudgetBlocked):
                self.budget(snapshot_sha256="0"*64).client_for(self.f.q, self.rev, "generate")
            transport.assert_not_called()

    def test_timeout_keeps_unknown_and_no_replay_after_settlement(self):
        client = self.budget().client_for(self.f.q, self.rev, "generate")
        with patch("requests.Session.post", side_effect=requests.Timeout("test-only-key")) as transport:
            with self.assertRaises(Exception) as err:
                client.chat("system", "user")
            self.assertNotIn("test-only-key", str(err.exception))
            self.assertEqual(spend_budget.snapshot(self.path, "a", "e")["unknown_count"], 1)
            spend_budget.settle(self.path, "a", "e", self.rev.attempt_id("generate"),
                                actual_fen=1, bill_id="bill", evidence_ref="fixture")
            with self.assertRaises(ValueError):
                spend_budget.reserve_dispatch(self.path, "a", "e", "another", "deepseek", 1,
                                              authorized=True, single_use=True)
            transport.assert_called_once()

    def test_cli_plan_requires_exact_model_and_explicit_approval(self):
        import contextlib
        import io
        from pathlib import Path
        from ttauto.single_model_trial import main
        args = ["--workspace", str(self.f.root), "--config",
                str(Path(__file__).resolve().parents[1] / "config.yaml"),
                "--task", self.f.task.task_id, "--account", "cli-a", "--envelope", "cli-e",
                "--cap-fen", "25"]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["prepare", *args]), 0)
            plan = json.loads((self.f.root / "trial-plan.json").read_text())
            run = ["run", *args, "--revision", plan["revision_id"],
                   "--snapshot-sha256", plan["snapshot_sha256"]]
            with patch("getpass.getpass") as key, patch("requests.Session.post") as transport:
                with self.assertRaises(SystemExit):
                    main(run)
                with self.assertRaises(SystemExit):
                    main(run + ["--approve-one-call", "--confirm-provider-cap", "--model", "deepseek-v4-pro"])
                key.assert_not_called()
                transport.assert_not_called()
