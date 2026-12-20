"""Version identity checks use real content hashing, not review pass fixtures."""
import copy
import unittest
from types import SimpleNamespace as NS

from content_quality.models import compute_content_hash
from content_quality.orchestrator import _require_review_identity, _require_revision_identity


class ReviewIdentityTests(unittest.TestCase):
    def setUp(self):
        self.draft = NS(content_type='article', title='公交信息', body='站点设有座椅。', tags=['交通'])
        self.sha = compute_content_hash(self.draft)
        self.ctx = NS(draft=self.draft, content_sha256=self.sha)

    def revision(self, changed=True):
        draft = copy.deepcopy(self.draft)
        if changed:
            draft.body += '入口连接步道。'
        return NS(applied=changed, old_sha256=self.sha, new_sha256=compute_content_hash(draft),
                  new_draft=draft, invalidates_previous_review=True)

    def test_valid_review_and_noncontent_metadata(self):
        _require_review_identity(self.ctx, self.sha)
        self.draft.generated_by = 'different-model'
        _require_review_identity(self.ctx, self.sha)

    def test_stale_hash_and_mutated_tags_refused(self):
        self.draft.tags.append('新增标签')
        with self.assertRaisesRegex(ValueError, 'REVIEW_CONTENT_IDENTITY_MISMATCH'):
            _require_review_identity(self.ctx, self.sha)

    def test_changed_context_hash_cannot_rebind_original_record(self):
        self.draft.body += '新增正文。'
        self.ctx.content_sha256 = compute_content_hash(self.draft)
        with self.assertRaisesRegex(ValueError, 'REVIEW_CONTENT_IDENTITY_MISMATCH'):
            _require_review_identity(self.ctx, self.sha)

    def test_missing_draft_refused(self):
        self.ctx.draft = None
        self.ctx.content_sha256 = compute_content_hash(None)
        with self.assertRaisesRegex(ValueError, 'REVIEW_CONTENT_IDENTITY_MISMATCH'):
            _require_review_identity(self.ctx, self.ctx.content_sha256)

    def test_valid_revision_and_noop(self):
        for changed in (True, False):
            with self.subTest(changed=changed):
                _require_revision_identity(self.ctx, self.sha, self.revision(changed))
        self.assertEqual(compute_content_hash(self.draft), self.sha)

    def test_forged_hash_old_version_and_noop_refused(self):
        for update in ({'new_sha256': self.sha}, {'old_sha256': 'wrong'},
                       {'applied': False}, {'applied': 1}, {'new_draft': None},
                       {'invalidates_previous_review': False}):
            with self.subTest(update=update):
                rev = self.revision()
                vars(rev).update(update)
                with self.assertRaisesRegex(ValueError, 'REVISION_CONTENT_IDENTITY_MISMATCH'):
                    _require_revision_identity(self.ctx, self.sha, rev)
        rev = self.revision(False)
        rev.applied = True
        with self.assertRaisesRegex(ValueError, 'REVISION_CONTENT_IDENTITY_MISMATCH'):
            _require_revision_identity(self.ctx, self.sha, rev)

    def test_mutated_original_after_revision_refused(self):
        rev = self.revision()
        self.draft.body = rev.new_draft.body
        with self.assertRaisesRegex(ValueError, 'REVIEW_CONTENT_IDENTITY_MISMATCH'):
            _require_revision_identity(self.ctx, self.sha, rev)

    def test_revision_mutated_after_hash_refused(self):
        rev = self.revision()
        rev.new_draft.title = '修改标题'
        with self.assertRaisesRegex(ValueError, 'REVISION_CONTENT_IDENTITY_MISMATCH'):
            _require_revision_identity(self.ctx, self.sha, rev)


if __name__ == '__main__':
    unittest.main()
