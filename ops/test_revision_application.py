"""Exercise the actual revision plan and application with version checks."""
import copy
import unittest
from types import SimpleNamespace as NS

from content_quality.models import compute_content_hash
from content_quality.orchestrator import _require_revision_identity
from content_quality.revision_engine import apply, plan, RevisionIssue


class RevisionApplicationTests(unittest.TestCase):
    def setUp(self):
        self.sentence = '本次活动安排已经正式通知有关部门。'
        self.draft = NS(content_type='article', title='公交信息',
                        body=self.sentence * 2, tags=['交通'], facts=[{'text': '原始证据'}])
        self.ctx = NS(draft=self.draft, content_sha256=compute_content_hash(self.draft))

    def finding(self, code='STRUCT_DUPLICATE_SENTENCE', auto=True, severity='major'):
        return NS(code=code, auto_fixable=auto, severity=severity, location='body',
                  evidence=self.sentence, suggestion='删除重复句', basis='fixture')

    def issues(self, *findings):
        return plan(self.ctx, {'fixture': NS(findings=list(findings))})

    def direct(self, code, auto=True):
        return RevisionIssue(code, 'body', 'major', '', '', '', auto_fixable=auto)

    def test_actual_revision_preserves_original_and_binds_new_version(self):
        before = copy.deepcopy(self.draft)
        r = apply(self.ctx, self.issues(self.finding()))
        self.assertTrue(r.applied)
        self.assertEqual(r.new_draft.body, self.sentence)
        self.assertEqual(r.new_draft.facts, before.facts)
        self.assertEqual(r.new_draft.tags, before.tags)
        self.assertEqual(self.draft, before)
        self.assertNotEqual(r.old_sha256, r.new_sha256)
        self.assertTrue(r.invalidates_previous_review)
        _require_revision_identity(self.ctx, self.ctx.content_sha256, r)

    def test_empty_plan_does_not_change_text(self):
        r = apply(self.ctx, [])
        self.assertFalse(r.applied)
        self.assertEqual(r.changes, [])
        self.assertEqual(r.new_draft, self.draft)
        self.assertEqual(r.new_sha256, self.ctx.content_sha256)
        _require_revision_identity(self.ctx, self.ctx.content_sha256, r)

    def test_protected_findings_not_planned_at_any_severity(self):
        for prefix in ('FACT_', 'LICENSE_', 'MEDIA_', 'POLICY_'):
            for severity in ('major', 'minor', 'blocking'):
                with self.subTest(prefix=prefix, severity=severity):
                    self.assertEqual(self.issues(self.finding(prefix + 'EXAMPLE', severity=severity)), [])

    def test_direct_unsafe_or_disabled_issues_do_not_change_draft(self):
        for issue in (self.direct('FACT_EXAMPLE'), self.direct('MEDIA_EXAMPLE'),
                      self.direct('STRUCT_DUPLICATE_SENTENCE', False),
                      self.direct('STRUCT_DUPLICATE_SENTENCE', 1)):
            with self.subTest(code=issue.code, auto=issue.auto_fixable):
                r = apply(self.ctx, [issue])
                self.assertFalse(r.applied)
                self.assertEqual(r.new_draft, self.draft)
                self.assertTrue(r.skipped)
                _require_revision_identity(self.ctx, self.ctx.content_sha256, r)

    def test_stale_input_hash_refused_before_change(self):
        self.draft.tags.append('新标签')
        with self.assertRaisesRegex(ValueError, 'REVISION_CONTENT_IDENTITY_MISMATCH'):
            apply(self.ctx, self.issues(self.finding()))
        self.assertEqual(self.draft.body, self.sentence * 2)

    def test_mixed_plan_keeps_safe_issue_only(self):
        issues = self.issues(self.finding('FACT_EXAMPLE'), self.finding(), self.finding(auto=False))
        self.assertEqual([i.code for i in issues], ['STRUCT_DUPLICATE_SENTENCE'])
        self.assertTrue(apply(self.ctx, issues).applied)

    def test_valid_noop_has_consistent_version(self):
        self.draft.body = self.sentence
        self.ctx.content_sha256 = compute_content_hash(self.draft)
        r = apply(self.ctx, self.issues(self.finding()))
        self.assertFalse(r.applied)
        self.assertEqual(r.new_draft, self.draft)
        _require_revision_identity(self.ctx, self.ctx.content_sha256, r)

    def test_no_aliased_original_nested_data(self):
        r = apply(self.ctx, self.issues(self.finding()))
        r.new_draft.facts[0]['text'] = '变更'
        self.assertEqual(self.draft.facts[0]['text'], '原始证据')
        with self.assertRaisesRegex(ValueError, 'REVISION_CONTENT_IDENTITY_MISMATCH'):
            _require_revision_identity(self.ctx, self.ctx.content_sha256, r)


if __name__ == '__main__':
    unittest.main()
