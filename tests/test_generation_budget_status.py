"""Generation failure status with a real budget client and local HTTP fixture."""
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_budgeted_model_client as fixture_module
from ttauto.writer import service
from ttauto.spend_budget import snapshot


class GenerationBudgetStatusTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.BudgetedModelClientTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in [('build_material_sections', SimpleNamespace(manifest={})),
                            ('_review_gate', None), ('evidence_gate', {'blocked': False}),
                            ('build_user_prompt', 'fixture prompt')]:
            stack.enter_context(patch.object(service, name, return_value=value))

    def generate(self, **changes):
        client = self.fixture.client(**changes)
        return service.ContentGenerationService(client).generate({'title': 'fixture'}, 'article')

    def test_budget_refusal_is_blocked_without_http(self):
        result = self.generate(authorized=False)
        self.assertFalse(result.ok)
        self.assertEqual(result.model_status, 'MODEL_BLOCKED')
        self.assertEqual(result.error_type, 'ModelBudgetBlocked')
        self.assertIsNone(result.draft)
        self.assertEqual(self.fixture.server.received, [])
        self.assertEqual(snapshot(*self.fixture.args)['reserved_fen'], 0)

    def test_disconnect_then_retry_reports_distinct_states(self):
        self.fixture.server.mode = 'disconnect'
        first = self.generate()
        self.assertEqual(first.model_status, 'MODEL_FAILED')
        self.assertEqual(first.error_type, 'ModelConnectionError')
        second = self.generate()
        self.assertEqual(second.model_status, 'MODEL_BLOCKED')
        self.assertEqual(second.error_type, 'ModelBudgetBlocked')
        self.assertEqual(len(self.fixture.server.received), 1)
        self.assertEqual(snapshot(*self.fixture.args)['unknown_count'], 1)


if __name__ == '__main__':
    unittest.main()
