import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_diagnosed_experiment as fixture
from test_management_work_review import page_doc
from ttauto.management_experiments import experiment_summary
from ttauto import management_experiments as module
from ttauto.management_html import render


class ManagementExperimentTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.DiagnosedExperimentTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def summary(self, account="a", start="2026-12-18", end="2026-12-20", offset="+08:00"):
        return experiment_summary(self.f.registry, self.f.f.db, self.f.f.objects, account, start, end, offset)

    def page(self, data):
        doc = page_doc({})
        doc["experiment_review"] = {"status": "READ_OK", "data": data}
        return render(doc)

    def test_actual_observation_read_only_and_redacted(self):
        proposal = self.f.register()
        self.f.follow()
        before = self.f.registry.read_bytes(), self.f.f.db.read_bytes()
        r = self.summary(start="2026-12-19", end="2026-12-19")
        self.assertEqual(r["proposal_count"], 1)
        self.assertEqual(r["signal_counts"]["REVIEW_STOP"], 1)
        self.assertEqual(r["declared_cost_change_counts"]["UNCHANGED"], 1)
        self.assertFalse(r["action_authorized"])
        self.assertFalse(r["implementation_verified"])
        html = self.page(r)
        self.assertIn("<dt>建议停止复核</dt><dd>1</dd>", html)
        self.assertIn("<dt>声明成本不变方案</dt><dd>1</dd>", html)
        self.assertNotIn(proposal["proposal_id"], html + json.dumps(r))
        self.assertEqual(before, (self.f.registry.read_bytes(), self.f.f.db.read_bytes()))

    def test_missing_followup_unknown(self):
        self.f.register()
        r = self.summary()
        self.assertEqual(r["signal_counts"]["INSUFFICIENT_OBSERVATION"], 1)
        self.assertEqual(r["declared_cost_change_counts"]["UNKNOWN"], 1)
        self.assertIn("<dt>成本变化未知方案</dt><dd>1</dd>", self.page(r))

    def test_empty_and_outside_scope(self):
        self.assertEqual(self.summary()["proposal_count"], 0)
        self.f.register()
        self.assertEqual(self.summary(account="b")["proposal_count"], 0)
        self.assertEqual(self.summary(start="2026-12-21", end="2026-12-21")["proposal_count"], 0)

    def test_legacy_cost_change_unknown(self):
        self.f.f.plan.pop("allocation_policy")
        self.f.register()
        self.f.follow()
        r = self.summary()
        self.assertEqual(r["signal_counts"]["REVIEW_STOP"], 1)
        self.assertEqual(r["declared_cost_change_counts"]["UNKNOWN"], 1)

    def test_tamper_offset_and_limit_refused(self):
        self.f.register()
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.summary(offset="+07:00")
        with patch.object(module, "MAX_PROPOSALS", 0), self.assertRaisesRegex(ValueError, "too many"):
            self.summary()
        with patch.object(module, "MAX_DOCUMENT_BYTES", 1), self.assertRaisesRegex(ValueError, "oversized"):
            self.summary()
        with closing(sqlite3.connect(self.f.registry)) as db, db:
            db.execute("UPDATE proposals SET document='{}'")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.summary()

    def test_selection_change_refused(self):
        self.f.register()
        rows = module._selection(self.f.registry, "a", "2026-12-18", "2026-12-20")
        with patch.object(module, "_selection", side_effect=[rows, []]), self.assertRaisesRegex(ValueError, "selection changed"):
            self.summary()

    def test_legacy_and_unavailable_page(self):
        doc = page_doc({})
        self.assertNotIn("经营策略观察", render(doc))
        doc["experiment_review"] = {"status": "UNAVAILABLE_OR_INVALID", "data": None}
        self.assertIn("经营策略观察", render(doc))
        self.assertIn("数据不可用或无效", render(doc))
        doc["experiment_review"] = {"status": "READ_OK", "data": {"action_authorized": True, "proposal_count": 999}}
        self.assertNotIn("999", render(doc))


if __name__ == "__main__":
    unittest.main()
