"""Execution guard for operational scripts with fixed production paths."""
from __future__ import annotations

from pathlib import Path

LIVE_HOOKS = Path("/workspace/daily_run/hooks").resolve()


def is_live_hooks_path(script_file: str | Path) -> bool:
    return Path(script_file).resolve().parent == LIVE_HOOKS


def require_live_hooks_path(script_file: str | Path) -> None:
    if not is_live_hooks_path(script_file):
        print("REFUSE: exported operations hook is inert outside /workspace/daily_run/hooks")
        raise SystemExit(64)
