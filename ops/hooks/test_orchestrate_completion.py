"""Offline tests for the production-bound daily orchestrator's exit status."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))

from activation import is_live_hooks_path  # noqa: E402
from orchestrate import MAX_READY, completion_exit_code  # noqa: E402


class CompletionExitCodeTests(unittest.TestCase):
    def test_candidate_shortfall_is_failure(self) -> None:
        self.assertEqual(completion_exit_code(1, "pool_or_limit_exhausted"), 3)

    def test_zero_ready_is_failure(self) -> None:
        self.assertEqual(completion_exit_code(0), 3)

    def test_target_met_is_success(self) -> None:
        self.assertEqual(completion_exit_code(MAX_READY, "target_met"), 0)

    def test_cost_cap_code_is_preserved(self) -> None:
        self.assertEqual(completion_exit_code(1, "COST_CAP"), 2)

    def test_copy_is_inert_until_promoted(self) -> None:
        self.assertFalse(is_live_hooks_path(__file__))
        self.assertTrue(is_live_hooks_path("/workspace/daily_run/hooks/orchestrate.py"))


if __name__ == "__main__":
    unittest.main()
