"""Real finance reconciliation and digest aggregation; archive boundary is a fixture."""
import unittest
from unittest.mock import patch

from ttauto.finance import reconcile
from ttauto.metrics import METRICS
from ttauto import operations_digest as module


def period(day, *, complete=False, records=()):
    doc = {"schema": "finance-v1", "currency": "CNY", "account_id": "a",
           "start": day, "end": day,
           "coverage": {kind: {"complete": complete, "evidence_ref": "coverage:" + kind}
                        for kind in ("revenue", "cost")},
           "records": [dict(account_id="a", date=day, source="fixture", record_id=str(i),
                            evidence_ref="record:" + str(i), kind=kind, state=state, amount_fen=amount)
                       for i, (kind, state, amount) in enumerate(records)]}
    return {"bundle_id": day, "report": {"finance": reconcile(doc), "start": day,
            "end": day, "metrics": {"observed_work_totals": {
                name: {"known_delta_subtotal": None, "complete_for_supplied_works": False}
                for name in METRICS}, "source": "fixture", "works": {}}}}


class DigestActualTests(unittest.TestCase):
    def report(self, periods, gaps=()):
        with patch.object(module, "audited_periods", return_value=(periods, list(gaps))):
            return module.digest(None, None, "a", "2026-12-15", "2026-12-16", "+08:00")

    def test_missing_cost_is_unknown(self):
        r = self.report([period("2026-12-15", records=[("revenue", "actual", 1500)])])
        totals = r["declared_finance_subtotals"]
        self.assertEqual(totals["revenue"]["actual_fen"], 1500)
        self.assertIsNone(totals["cost"]["actual_fen"])
        self.assertEqual(totals["cost"]["actual_count"], 0)
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_estimated_and_unknown_are_not_actual_zero(self):
        r = self.report([period("2026-12-15", complete=True,
                                records=[("cost", "estimated", 120), ("revenue", "unknown", None)])])
        totals = r["declared_finance_subtotals"]
        self.assertIsNone(totals["cost"]["actual_fen"])
        self.assertIsNone(totals["revenue"]["actual_fen"])
        self.assertEqual(totals["cost"]["estimated_fen"], 120)
        self.assertEqual(totals["revenue"]["unresolved_count"], 1)
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_explicit_zero_record_is_preserved(self):
        r = self.report([period("2026-12-15", records=[("cost", "actual", 0)])])
        self.assertEqual(r["declared_finance_subtotals"]["cost"]["actual_fen"], 0)
        self.assertEqual(r["declared_finance_subtotals"]["cost"]["actual_count"], 1)
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_complete_empty_declaration_is_zero(self):
        r = self.report([period("2026-12-15", complete=True)])
        self.assertEqual(r["declared_finance_subtotals"]["cost"]["actual_fen"], 0)
        self.assertEqual(r["declared_reconciled_net_fen"], 0)
        self.assertFalse(r["source_authenticity_verified"])

    def test_gap_does_not_establish_zero(self):
        r = self.report([period("2026-12-15", complete=True)], [{"start": "missing", "end": "missing"}])
        self.assertIsNone(r["declared_finance_subtotals"]["cost"]["actual_fen"])
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_known_partial_subtotal_is_retained(self):
        r = self.report([period("2026-12-15", records=[("cost", "actual", 60)]),
                         period("2026-12-16")])
        self.assertEqual(r["declared_finance_subtotals"]["cost"]["actual_fen"], 60)
        self.assertIsNone(r["declared_reconciled_net_fen"])

    def test_complete_net_preserved(self):
        r = self.report([period("2026-12-15", complete=True,
                                records=[("revenue", "actual", 1500), ("cost", "actual", 600)])])
        self.assertEqual(r["declared_finance_subtotals"]["cost"]["actual_fen"], 600)
        self.assertEqual(r["declared_reconciled_net_fen"], 900)

    def test_no_archive_unknown(self):
        r = self.report([])
        self.assertIsNone(r["declared_finance_subtotals"]["cost"]["actual_fen"])
        self.assertIsNone(r["declared_reconciled_net_fen"])


if __name__ == "__main__":
    unittest.main()
