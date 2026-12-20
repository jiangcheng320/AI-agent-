import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest

from ttauto.finance import main, reconcile


def row(record_id, kind, amount, work=None, state="actual", **changes):
    record = dict(account_id="account-a", date="2026-12-16", source="statement",
                  record_id=record_id, kind=kind, amount_fen=amount,
                  work_id=work, state=state, evidence_ref="local:statement/" + record_id)
    record.update(changes)
    return record


def snapshot(*records):
    return dict(schema="finance-v1", account_id="account-a", currency="CNY",
                start="2026-12-01", end="2026-12-31",
                coverage={k: dict(complete=True, evidence_ref="local:coverage/" + k)
                          for k in ("revenue", "cost")}, records=list(records))


class FinanceTests(unittest.TestCase):
    def test_account_net_includes_unallocated_and_failed_cost(self):
        result = reconcile(snapshot(row("r", "revenue", 1000, "w1"),
                                    row("c", "cost", 200, "w1"),
                                    row("f", "cost", 150), row("h", "cost", 50)))
        self.assertEqual(result["declared_reconciled_net_fen"], 600)
        self.assertEqual(result["works"]["w1"]["recorded_attributed_balance_fen"], 800)
        self.assertEqual(result["unallocated"]["cost"]["actual_fen"], 200)
        self.assertIs(result["source_authenticity_verified"], False)

    def test_loss_and_explicit_zero(self):
        self.assertEqual(reconcile(snapshot(row("r", "revenue", 0), row("c", "cost", 50)))["declared_reconciled_net_fen"], -50)

    def test_unknown_cost_blocks_net(self):
        result = reconcile(snapshot(row("r", "revenue", 100), row("c", "cost", None, state="unknown")))
        self.assertIsNone(result["declared_reconciled_net_fen"])
        self.assertEqual(result["totals"]["cost"]["unresolved_count"], 1)

    def test_estimate_separated(self):
        result = reconcile(snapshot(row("r", "revenue", 100, state="estimated"), row("c", "cost", 20)))
        self.assertIsNone(result["declared_reconciled_net_fen"])
        self.assertEqual(result["totals"]["revenue"]["estimated_fen"], 100)
        self.assertEqual(result["totals"]["revenue"]["actual_fen"], 0)

    def test_incomplete_coverage_blocks_profit(self):
        doc = snapshot(row("r", "revenue", 100))
        doc["coverage"]["cost"] = {"complete": False}
        self.assertIsNone(reconcile(doc)["declared_reconciled_net_fen"])

    def test_complete_coverage_requires_evidence(self):
        doc = snapshot()
        del doc["coverage"]["cost"]["evidence_ref"]
        with self.assertRaises(ValueError):
            reconcile(doc)

    def test_duplicate_records_rejected(self):
        with self.assertRaises(ValueError):
            reconcile(snapshot(row("a", "revenue", 100), row("a", "cost", 20)))

    def test_account_period_currency_rejected(self):
        for record in (row("a", "revenue", 1, account_id="other"), row("a", "revenue", 1, date="2027-01-01")):
            with self.assertRaises(ValueError):
                reconcile(snapshot(record))
        doc = snapshot()
        doc["currency"] = "USD"
        with self.assertRaises(ValueError):
            reconcile(doc)

    def test_invalid_amount_rejected(self):
        for amount in (True, -1, 1.5, "100", None):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                reconcile(snapshot(row("a", "cost", amount)))
        with self.assertRaises(ValueError):
            reconcile(snapshot(row("a", "cost", 0, state="unknown")))

    def test_no_input_mutation(self):
        doc = snapshot(row("r", "revenue", 10, "w"))
        before = copy.deepcopy(doc)
        reconcile(doc)
        self.assertEqual(before, doc)

    def test_cli_valid_incomplete_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "snapshot.json"
            doc = snapshot(row("r", "revenue", 100), row("c", "cost", 1))
            for expected in (0, 1):
                path.write_text(json.dumps(doc), encoding="utf-8")
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main([str(path)]), expected)
                self.assertEqual(json.loads(output.getvalue())["records_count"], 2)
                doc["coverage"]["cost"]["complete"] = False
            for raw in ('{"schema":"finance-v1","schema":"bad"}', '{"x": NaN}'):
                path.write_text(raw, encoding="utf-8")
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                    self.assertEqual(main([str(path)]), 2)
                    self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
