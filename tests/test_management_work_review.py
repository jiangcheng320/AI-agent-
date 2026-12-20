import copy
import json
import unittest
from unittest.mock import patch

from ttauto.management_finance import finance_summary
from ttauto.management_html import render
from ttauto import management_finance as module
import test_archived_work_review


def page_doc(finance):
    return {"schema": "management-snapshot-v1", "read_only": True,
            "publish_authorized": False, "payment_authorized": False, "action_authorized": False,
            "generation_day": "2026-12-15", "start_date": "2026-12-15", "end_date": "2026-12-16",
            "alerts": [], "sections": {"finance": {"status": "READ_OK", "data": finance}}}


class ManagementWorkReviewTests(unittest.TestCase):
    def setUp(self):
        self.f = test_archived_work_review.ArchivedWorkReviewTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def summary(self, end="2026-12-15"):
        return finance_summary(self.f.db, self.f.objects, "a", "2026-12-15", end, "+08:00")

    def test_archive_to_page_read_only_and_redacted(self):
        self.f.save()
        before = self.f.db.read_bytes()
        result = self.summary()
        review = result["work_review"]
        self.assertEqual(review["work_period_counts"], {
            "REVIEW_NEGATIVE_ATTRIBUTED_BALANCE": 2, "REVIEW_ZERO_ATTRIBUTED_BALANCE": 0,
            "OBSERVE_POSITIVE_ATTRIBUTED_BALANCE": 1, "INSUFFICIENT_ACCOUNTING": 0})
        self.assertTrue(review["archived_period_coverage_complete"])
        self.assertFalse(review["action_authorized"])
        doc = page_doc(result)
        original = copy.deepcopy(doc)
        html = render(doc)
        self.assertIn("<dt>负归属余额记录</dt><dd>2</dd>", html)
        self.assertIn("<dt>正归属余额记录</dt><dd>1</dd>", html)
        self.assertIn("同一作品可重复出现", html)
        for marker in ('receipt:a1', 'a1revenue', 'task-a1', 'finance_evidence'):
            self.assertNotIn(marker, json.dumps(review))
            self.assertNotIn(marker, html)
        self.assertEqual(original, doc)
        self.assertEqual(before, self.f.db.read_bytes())

    def test_multiple_periods_count_occurrences(self):
        self.f.save()
        self.f.save(16)
        review = self.summary("2026-12-16")["work_review"]
        self.assertEqual(review["period_count"], 2)
        self.assertEqual(review["work_period_counts"]["REVIEW_NEGATIVE_ATTRIBUTED_BALANCE"], 4)

    def test_missing_period_visible(self):
        self.f.save()
        result = self.summary("2026-12-16")
        self.assertFalse(result["work_review"]["archived_period_coverage_complete"])
        self.assertIn("不完整或未知", render(page_doc(result)))
        self.assertIsNone(result["declared_reconciled_net_fen"])

    def test_empty_not_zero(self):
        result = self.summary()
        self.assertIsNone(result["work_review"]["work_period_counts"])
        self.assertIn("<dt>负归属余额记录</dt><dd>未知</dd>", render(page_doc(result)))

    def test_read_failure_preserves_finance(self):
        self.f.save()
        with patch.object(module, "archived_work_review", side_effect=ValueError("private path")):
            result = self.summary()
        self.assertEqual(result["declared_reconciled_net_fen"], -200)
        self.assertEqual(result["work_review"]["status"], "UNAVAILABLE_OR_INVALID")
        html = render(page_doc(result))
        self.assertIn("作品经营复核", html)
        self.assertIn("数据不可用或无效", html)
        self.assertNotIn("private path", html)

    def test_changed_archive_selection_refused(self):
        self.f.save()
        actual = module.archived_work_review(self.f.db, self.f.objects, "a", "2026-12-15", "2026-12-15", "+08:00")
        actual["period_reviews"][0]["bundle_id"] = "changed"
        with patch.object(module, "archived_work_review", return_value=actual):
            result = self.summary()
        self.assertEqual(result["work_review"]["status"], "UNAVAILABLE_OR_INVALID")

    def test_legacy_snapshot_and_bad_authorization(self):
        result = self.summary()
        review = result.pop("work_review")
        self.assertNotIn("作品经营复核", render(page_doc(result)))
        review.update(action_authorized=True, work_period_counts={"REVIEW_NEGATIVE_ATTRIBUTED_BALANCE": 999})
        result["work_review"] = review
        html = render(page_doc(result))
        self.assertIn("作品经营复核", html)
        self.assertNotIn("999", html)


if __name__ == "__main__":
    unittest.main()
