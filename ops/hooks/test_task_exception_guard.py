"""No-model verification of the per-task exception guard. Does not write out/ or call APIs."""
from __future__ import annotations

import sys
from pathlib import Path

HOOKS = Path(__file__).resolve().parent
if str(HOOKS) not in sys.path:
    sys.path.insert(0, str(HOOKS))

from task_guard import CostCapAbort, is_cost_cap, record_task_exception, run_guarded_task  # noqa: E402


def _overflow():
    raise OverflowError("updated_at out of range: 999999-01-01T00:00:00+08:00")


def _ok():
    return {"result": "READY", "stage": "done"}


def _cap():
    raise CostCapAbort({"result": "FAIL", "stage": "generate", "reason": "COST_CAP"})


def main() -> int:
    attempts = []
    # 1) OverflowError on task A → recorded, continue
    status, rec = run_guarded_task(_overflow, {"task_id": "taskA", "title": "bad updated_at"}, stage="exception")
    assert status == "fail", status
    assert rec["result"] == "FAIL"
    assert rec["exc_type"] == "OverflowError"
    assert "OverflowError" in rec["reason"]
    attempts.append(rec)

    # 2) next task still runs
    status, rec = run_guarded_task(_ok, {"task_id": "taskB"})
    assert status == "ok" and rec["result"] == "READY"
    attempts.append(rec)

    # 3) cost cap must abort the loop, not be recorded as a skip-and-continue
    stopped = False
    try:
        run_guarded_task(_cap, {"task_id": "taskC"})
    except CostCapAbort as exc:
        stopped = True
        assert exc.rec.get("reason") == "COST_CAP"
        attempts.append(exc.rec)
    assert stopped, "COST_CAP was swallowed"
    # a subsequent task would not run after CostCapAbort
    assert is_cost_cap(CostCapAbort())
    assert len(attempts) == 3
    print("GUARD_TEST_OK", {"failures_recorded": 1, "continued": True, "cost_cap_stopped_run": True, "exc_type": attempts[0]["exc_type"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
