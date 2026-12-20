import importlib.util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("image_budget", Path(__file__).resolve().parents[1] / "ttauto/media/image_budget.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def allowed(env, base="base", model="model"):
    return m.remote_image_allowed(env, base=base, model=model, expected_base="base", expected_model="model")[0]


class ImageBudgetTests(unittest.TestCase):
    def test_credentials_not_authorization(self):
        self.assertFalse(allowed({"TTAUTO_IMAGE_API_KEY": "fake"}))

    def test_only_exact_opt_in(self):
        for value in (None, "true", "0", " 1", True):
            self.assertFalse(allowed({"TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED": value}))
        self.assertTrue(allowed({"TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED": "1"}))

    def test_unpriced_route_or_model_blocked(self):
        env = {"TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED": "1"}
        self.assertFalse(allowed(env, base="other"))
        self.assertFalse(allowed(env, model="other"))

    def test_default_caps(self):
        b = m.ImageCallBudget()
        self.assertTrue(b.reserve("a")[0])
        self.assertTrue(b.reserve("a")[0])
        self.assertFalse(b.reserve("a")[0])
        self.assertTrue(b.reserve("b")[0])
        self.assertTrue(b.reserve("b")[0])
        self.assertFalse(b.reserve("c")[0])
        self.assertEqual(b.snapshot()["estimated_cost_yuan"], 0.48)
        self.assertIsNone(b.snapshot()["actual_cost_yuan"])

    def test_decimal_boundary(self):
        b = m.ImageCallBudget(max_per_article=10, max_per_batch=10, unit_cost=0.1, max_cost=0.3)
        self.assertEqual([b.reserve("a")[0] for _ in range(4)], [True, True, True, False])

    def test_zero_caps(self):
        for kwargs in ({"max_cost": 0}, {"max_per_article": 0}, {"max_per_batch": 0}):
            self.assertFalse(m.ImageCallBudget(**kwargs).reserve("a")[0])

    def test_invalid_config(self):
        for kwargs in ({"unit_cost": 0}, {"unit_cost": float("nan")}, {"max_cost": float("inf")},
                       {"max_cost": -1}, {"max_per_article": True}, {"max_per_batch": 1.5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                m.ImageCallBudget(**kwargs)

    def test_concurrent_reserve(self):
        b = m.ImageCallBudget(max_per_article=100, max_per_batch=100, unit_cost=0.12, max_cost=0.5)
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(lambda i: b.reserve(str(i))[0], range(200)))
        self.assertEqual(sum(results), 4)
        self.assertEqual(b.snapshot()["batch_calls"], 4)

    def test_consume_cannot_bypass(self):
        b = m.ImageCallBudget(max_per_article=1)
        b.consume("a")
        with self.assertRaises(ValueError):
            b.consume("a")
        self.assertEqual(b.batch_calls, 1)

    def test_check_does_not_consume_and_snapshot_is_copy(self):
        b = m.ImageCallBudget()
        self.assertTrue(b.check("a")[0])
        self.assertEqual(b.batch_calls, 0)
        b.reserve("a")
        b.snapshot()["article_calls"]["a"] = 99
        self.assertEqual(b.article_calls["a"], 1)


if __name__ == "__main__":
    unittest.main()
