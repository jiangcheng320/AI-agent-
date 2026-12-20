"""Local budget -> queue revision -> operations CSV, entirely synthetic data."""
import hashlib
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from ttauto import db_guard
from ttauto.operations_csv import convert, main
from ttauto.queue import TaskQueue
from ttauto.spend_budget import initialize, reserve, reserve_dispatch, settle
from ttauto.spend_evidence import settle_from_evidence
from ttauto.task_identity import task_attempt_id
from test_operations_csv import T, DATE


class SpendCostsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.budget = self.root / "budget.db"
        self.queue = self.root / "queue.db"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        initialize(self.budget, "demo", "one", 10000)
        db_guard.mark_as_test(self.queue)
        self.q = TaskQueue(self.queue).init_db()
        self.addCleanup(self.q.close)
        self.q.create_task(task_id="task001", dedup_key="one", task_type="news",
                           content_type="micro_post", payload={"content": {"body": "one"}})
        self.initial = self.q.get_content_revision("task001")
        self.q.update_status("task001", "COLLECTED", payload={"content": {"body": "two"}})
        self.export = self.q.get_content_revision("task001")
        name = "micro_post-" + hashlib.sha256(b"task001").hexdigest()[:24] + ".md"
        body = b"fixture draft"
        (self.root / name).write_bytes(body)
        sha = hashlib.sha256(body).hexdigest()
        self.manifest = self.root / "draft-manifest.json"
        self.item = dict(task_id="task001", revision_id=self.export.revision_id,
                         draft_sha256=sha, snapshot_sha256=self.export.snapshot_sha256,
                         content_type="micro_post", file_name=name,
                         exported_at="2026-12-14T08:00:00+08:00")
        self.manifest.write_text(json.dumps(dict(schema="draft-export-v1", count=1,
            items=[self.item], real_publish_executed=False)), encoding="utf-8")
        self.links = ("账号ID,任务ID,稿件版本ID,草稿SHA256,作品ID,体裁,发布状态,发布时间,回执证据\n"
                      f"demo,task001,{self.export.revision_id},{sha},001,微头条,已发布,"
                      "2026-12-14T09:00:00+08:00,fixture\n").encode()
        self.ledger = ("账号ID,作品ID,日期,来源,流水号,类别,状态,金额元\n"
                       f"demo,001,{DATE},fixture-revenue,R1,收入,实账,1.29\n"
                       f"demo,,{DATE},fixture-fixed,F1,成本,实账,0.09\n").encode()
        self.args = self.budget, "demo", "one"
        self.options = dict(account="demo", start=DATE, end=DATE,
            revenue_evidence="fixture-r", cost_evidence="fixture-c", draft_manifest=self.manifest,
            work_links=self.links, spend_db=self.budget, spend_queue=self.queue,
            spend_objects=self.objects, spend_envelope="one")

    def bill(self, attempt, bill, amount=20, date=DATE):
        reserve_dispatch(*self.args, attempt, "fixture-model", 100, authorized=True)
        doc = dict(schema="spend-bill-v1", currency="CNY", account_id="demo", envelope_id="one",
                   attempt_id=attempt, provider="fixture-model", bill_id=bill, actual_fen=amount)
        if date is not None:
            doc["accounting_date"] = date
        raw = json.dumps(doc).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (self.objects / digest).write_bytes(raw)
        settle_from_evidence(self.budget, self.objects, "demo", "one", attempt, digest)
        return self.objects / digest

    def review(self, ledger=None, **kwargs):
        return convert(T.encode(), ledger or self.ledger, **dict(self.options, **kwargs))

    def test_historical_and_unmapped_bills_and_period(self):
        self.bill(self.initial.attempt_id("generate"), "G1")
        self.bill(self.export.attempt_id("review"), "R2", amount=10)
        self.bill("unmatched", "U1", amount=5)
        self.bill(self.export.attempt_id("health"), "H1", amount=2)
        self.bill(self.initial.attempt_id("review"), "OUT", date="2026-12-14")
        self.q.update_status("task001", "COLLECTED", payload={"content": {"body": "three"}})
        self.bill(self.q.get_content_revision("task001").attempt_id("revise"), "LATER", amount=3)
        # Failed drafts still consume account budget.
        self.q.update_status("task001", "FAILED")
        self.q.close()
        before = self.budget.read_bytes(), self.queue.read_bytes()
        result = self.review()
        self.assertEqual(before, (self.budget.read_bytes(), self.queue.read_bytes()))
        report = result["review"]
        costs = report["local_spend_costs"]
        self.assertEqual(costs["included_declared_cost_fen"], 40)
        self.assertEqual(costs["included_count"], 5)
        self.assertEqual(costs["unresolved_count"], 0)
        self.assertEqual(report["account_declared_reconciled_net_fen"], 80)
        self.assertEqual(report["works"][0]["declared_attributed_balance_fen"], 99)
        self.assertFalse(costs["provider_billing_verified"])
        self.assertFalse(costs["account_coverage_verified"])
        self.assertFalse(report["action_authorized"])
        rows = {r["bill_id"]: r for r in costs["records"]}
        self.assertEqual(rows["G1"]["task_identity"]["revision_id"], self.initial.revision_id)
        self.assertEqual(rows["G1"]["task_identity"]["stage"], "generate")
        self.assertIsNone(rows["U1"]["task_identity"])
        self.assertEqual(rows["OUT"]["period_status"], "outside_period")
        self.assertIsNone(rows["LATER"]["work_id"])
        self.assertIsNone(rows["H1"]["work_id"])

    def test_undated_invalid_and_unsettled_cannot_report_profit(self):
        self.bill(self.initial.attempt_id("generate"), "G1")
        self.bill("legacy-date", "U1", date=None)
        self.bill("bad-date", "U2", date="2026-12-32")
        missing = self.bill("missing-object", "U3")
        missing.unlink()
        reserve_dispatch(*self.args, "legacy", "fixture-model", 50, authorized=True)
        settle(*self.args, "legacy", actual_fen=8, bill_id="U4", evidence_ref="manual-legacy")
        reserve(*self.args, "reserved", "fixture-model", 50, authorized=True)
        reserve_dispatch(*self.args, "unknown", "fixture-model", 50, authorized=True)
        result = self.review()
        report = result["review"]
        costs = report["local_spend_costs"]
        self.assertEqual(costs["included_declared_cost_fen"], 20)
        self.assertEqual(costs["unresolved_count"], 6)
        self.assertIsNone(report["account_declared_reconciled_net_fen"])
        self.assertIsNone(report["works"][0]["declared_attributed_balance_fen"])
        self.assertFalse(result["finance"]["coverage"]["cost"]["complete"])
        rows = {r["attempt_id"]: r for r in costs["records"]}
        self.assertEqual(rows["legacy-date"]["period_status"], "unknown_accounting_date")
        self.assertEqual(rows["bad-date"]["period_status"], "unknown_accounting_date")
        self.assertEqual(rows["missing-object"]["period_status"], "evidence_invalid")
        self.assertEqual(rows["legacy"]["period_status"], "legacy_unbound")
        self.assertEqual(rows["reserved"]["period_status"], "unsettled")
        self.assertIsNone(rows["unknown"]["declared_actual_fen"])

    def test_duplicate_manual_bill_refused(self):
        self.bill(self.initial.attempt_id("generate"), "G1")
        duplicate = self.ledger + f"demo,,{DATE},fixture-model,G1,成本,实账,0.20\n".encode()
        with self.assertRaisesRegex(ValueError, "duplicate accounting record"):
            self.review(ledger=duplicate)

    def test_missing_kind_is_not_guessed(self):
        self.q.create_task(task_id="no-kind", dedup_key="two", task_type="news")
        revision = self.q.get_content_revision("no-kind")
        self.bill(task_attempt_id("no-kind", "micro_post", revision.revision_id, "generate"), "G2")
        row, = self.review()["review"]["local_spend_costs"]["records"]
        self.assertIsNone(row["task_identity"])
        self.assertEqual(row["period_status"], "included")

    def test_no_exact_export_match_remains_account_cost(self):
        self.bill(self.initial.attempt_id("generate"), "G1")
        item = dict(self.item, snapshot_sha256="a" * 64)
        self.manifest.write_text(json.dumps(dict(schema="draft-export-v1", count=1,
            items=[item], real_publish_executed=False)), encoding="utf-8")
        result = self.review()
        row, = result["review"]["local_spend_costs"]["records"]
        self.assertIsNotNone(row["task_identity"])
        self.assertIsNone(row["work_id"])
        self.assertEqual(result["review"]["account_declared_reconciled_net_fen"], 100)
        self.assertIsNone(result["review"]["works"][0]["declared_attributed_balance_fen"])

    def test_manual_pending_and_incomplete_coverage(self):
        self.bill(self.initial.attempt_id("generate"), "G1", amount=0)
        pending = self.links.replace("已发布,2026-12-14T09:00:00+08:00".encode(), "审核中,".encode())
        result = self.review(work_links=pending, cost_evidence=None)
        costs = result["review"]["local_spend_costs"]
        self.assertEqual(costs["included_declared_cost_fen"], 0)
        self.assertIsNone(costs["records"][0]["work_id"])
        self.assertIsNone(result["review"]["account_declared_reconciled_net_fen"])

    def test_cli_period_cost_import(self):
        self.bill(self.initial.attempt_id("generate"), "G1")
        traffic, ledger, links = (self.root / n for n in ("traffic.csv", "ledger.csv", "links.csv"))
        traffic.write_text(T, encoding="utf-8")
        ledger.write_bytes(self.ledger)
        links.write_bytes(self.links)
        args = [str(traffic), str(ledger), "--work-links", str(links)]
        for key, value in self.options.items():
            if key != "work_links":
                args.extend(("--" + key.replace("_", "-"), str(value)))
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(out.getvalue())["account_declared_reconciled_net_fen"], 100)
            self.assertEqual(main(args + ["--spend-db", str(self.queue)]), 2)

    def test_pairing_and_account_mismatch(self):
        for options in (dict(spend_queue=None), dict(spend_envelope="different")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.review(**options)


if __name__ == "__main__":
    unittest.main()
