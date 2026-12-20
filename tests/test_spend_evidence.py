import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ttauto.spend_budget import initialize, reserve, reserve_dispatch, settle, snapshot
from ttauto.spend_evidence import settle_from_evidence, audit_settlements


class SpendEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "budget.sqlite"
        self.objects = self.root / "objects"
        self.objects.mkdir()
        initialize(self.path, "a", "e", 100)
        self.args = self.path, "a", "e"
        reserve_dispatch(*self.args, "attempt", "provider", 30, authorized=True)

    def put(self, **updates):
        doc = dict(schema="spend-bill-v1", currency="CNY", account_id="a", envelope_id="e",
                   attempt_id="attempt", provider="provider", bill_id="bill", actual_fen=20)
        doc.update(updates)
        raw = json.dumps(doc).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (self.objects / digest).write_bytes(raw)
        return digest

    def settle(self, digest, attempt="attempt"):
        return settle_from_evidence(self.path, self.objects, "a", "e", attempt, digest)

    def audit(self):
        return audit_settlements(self.path, self.objects, "a", "e")

    def test_evidence_settlement_and_idempotency(self):
        digest = self.put()
        result = self.settle(digest)
        self.assertEqual(result["remaining_admission_fen"], 80)
        self.assertEqual(result, self.settle(digest))
        before = self.path.read_bytes()
        audit = self.audit()
        self.assertTrue(audit["all_attempts_locally_reconciled"])
        self.assertEqual(audit["complete_locally_matched_cost_fen"], 20)
        self.assertFalse(audit["provider_billing_verified"])
        self.assertEqual(before, self.path.read_bytes())

    def test_identity_mismatch_keeps_hold(self):
        before = snapshot(*self.args)
        for field in ("account_id", "envelope_id", "attempt_id", "provider", "currency", "schema"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.settle(self.put(**{field: "wrong"}))
        self.assertEqual(snapshot(*self.args), before)

    def test_invalid_digest_and_tamper(self):
        digest = self.put()
        (self.objects / digest).write_bytes(b"changed")
        for candidate in (digest, "../bad", "0" * 64):
            with self.assertRaises(ValueError):
                self.settle(candidate)
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)

    def test_invalid_amount_and_explicit_zero(self):
        for value in (True, None, -1, 1.5):
            with self.assertRaises(ValueError):
                self.settle(self.put(actual_fen=value))
        self.settle(self.put(actual_fen=0))
        self.assertEqual(self.audit()["complete_locally_matched_cost_fen"], 0)

    def test_overrun_not_hidden(self):
        report = self.settle(self.put(actual_fen=31))
        self.assertTrue(report["blocked"])
        self.assertEqual(self.audit()["complete_locally_matched_cost_fen"], 31)

    def test_post_settlement_missing_evidence_not_zero(self):
        digest = self.put()
        self.settle(digest)
        (self.objects / digest).unlink()
        result = self.audit()
        self.assertFalse(result["all_attempts_locally_reconciled"])
        self.assertIsNone(result["complete_locally_matched_cost_fen"])
        self.assertEqual(result["records"][0]["evidence_status"], "evidence_invalid")
        self.assertEqual(result["budget_snapshot"]["declared_settled_fen"], 20)

    def test_legacy_and_pending_not_complete(self):
        self.assertIsNone(self.audit()["locally_matched_subtotal_fen"])
        settle(*self.args, "attempt", actual_fen=10, bill_id="legacy", evidence_ref="local:legacy")
        reserve(*self.args, "new", "provider", 10, authorized=True)
        result = self.audit()
        self.assertEqual([r["evidence_status"] for r in result["records"]], ["legacy_unbound", "unsettled"])
        self.assertIsNone(result["complete_locally_matched_cost_fen"])

    def test_duplicate_bill_does_not_release_second_hold(self):
        import sqlite3
        self.settle(self.put())
        reserve_dispatch(*self.args, "new", "provider", 30, authorized=True)
        with self.assertRaises(sqlite3.IntegrityError):
            self.settle(self.put(attempt_id="new"), "new")
        self.assertEqual(snapshot(*self.args)["unknown_count"], 1)
        result = self.audit()
        self.assertEqual(result["locally_matched_subtotal_fen"], 20)
        self.assertIsNone(result["complete_locally_matched_cost_fen"])

    def test_changed_bill_cannot_replace_settled(self):
        self.settle(self.put())
        with self.assertRaisesRegex(ValueError, "cannot be replaced"):
            self.settle(self.put(actual_fen=1))
        self.assertEqual(self.audit()["complete_locally_matched_cost_fen"], 20)


if __name__ == "__main__":
    unittest.main()
