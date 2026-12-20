"""Stable business identities and typed budget refusals over real local HTTP."""
import sqlite3
from contextlib import closing
from unittest import TestCase

import test_budgeted_model_client as fixture_module
from ttauto.writer.budgeted_client import build_offline_task_client, task_attempt_id
from ttauto.writer.model_client import ModelBudgetBlocked, ModelConnectionError, ModelError
from ttauto.spend_budget import snapshot


class TaskBudgetIdentityTests(TestCase):
    def setUp(self):
        # Reuse the existing real HTTP fixture, not its tests.
        self.fixture = fixture_module.BudgetedModelClientTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def client(self, stage='generate', **changes):
        f = self.fixture
        args = dict(task_id='task-1', content_type='article', revision='rev-1', stage=stage,
                    endpoint=f.endpoint, model='fixture', path=f.args[0], account_id='a',
                    envelope_id='e', bound_fen=30, authorized=True)
        return build_offline_task_client(**dict(args, **changes))

    def test_stable_identity_and_separate_stages(self):
        a = task_attempt_id('task-1', 'article', 'rev-1', 'generate')
        self.assertEqual(a, task_attempt_id('task-1', 'article', 'rev-1', 'generate'))
        ids = {task_attempt_id('task-1', 'article', 'rev-1', stage)
               for stage in ('generate', 'review', 'revise', 'rereview', 'health')}
        self.assertEqual(len(ids), 5)
        self.assertNotEqual(a, task_attempt_id('task-1', 'video', 'rev-1', 'generate'))
        self.assertNotEqual(a, task_attempt_id('task-1', 'article', 'rev-2', 'generate'))
        self.assertNotEqual(a, task_attempt_id('task-2', 'article', 'rev-1', 'generate'))
        self.assertNotIn('task-1', a)

    def test_invalid_identity_no_dispatch(self):
        for changes in ({'task_id': '../a'}, {'revision': ''}, {'revision': True},
                        {'stage': 'retry'}, {'content_type': 'other'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.client(**changes)
        self.assertEqual(self.fixture.server.received, [])

    def test_recreated_client_cannot_replay_after_settlement(self):
        f = self.fixture
        key = task_attempt_id('task-1', 'article', 'rev-1', 'generate')
        self.client().chat('s', 'u')
        with self.assertRaises(ModelBudgetBlocked):
            self.client('review').chat('s', 'u')
        f.settle(key)
        with self.assertRaises(ModelBudgetBlocked):
            self.client(model='different', bound_fen=20).chat('s', 'u')
        self.client('review').chat('s', 'u')
        self.assertEqual(len(f.server.received), 2)
        self.assertEqual(snapshot(*f.args)['unknown_count'], 1)

    def test_denial_is_not_network_failure_and_has_no_raw_chain(self):
        f = self.fixture
        with self.assertRaises(ModelBudgetBlocked) as result:
            self.client(authorized=False).chat('s', 'u')
        self.assertIsInstance(result.exception, ModelError)
        self.assertNotIsInstance(result.exception, ModelConnectionError)
        self.assertIsNone(result.exception.__cause__)
        self.assertIsNone(result.exception.__context__)
        self.assertEqual(f.server.received, [])
        self.assertEqual(snapshot(*f.args)['reserved_fen'], 0)

    def test_corrupt_database_is_typed_denial(self):
        f = self.fixture
        with closing(sqlite3.connect(f.args[0])) as db, db:
            db.execute('DROP TABLE attempts')
        with self.assertRaises(ModelBudgetBlocked):
            self.client().chat('s', 'u')
        self.assertEqual(f.server.received, [])

    def test_real_disconnect_distinct_from_admission_refusal(self):
        f = self.fixture
        f.server.mode = 'disconnect'
        with self.assertRaises(ModelConnectionError):
            self.client().chat('s', 'u')
        with self.assertRaises(ModelBudgetBlocked):
            self.client().chat('s', 'u')
        self.assertEqual(len(f.server.received), 1)
        self.assertEqual(snapshot(*f.args)['unknown_count'], 1)


if __name__ == '__main__':
    import unittest
    unittest.main()
