"""Durable task material revisions. Identity only; not a publishing/payment grant."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Optional

from ..task_identity import task_attempt_id
from .models import _finite_payload_float, _reject_payload_constant, _unique_payload_keys


class TaskRevisionError(ValueError):
    """The current task material revision cannot be established safely."""


@dataclass(frozen=True)
class TaskContentRevision:
    task_id: str
    ordinal: int
    revision_id: str
    content_type: Optional[str]
    snapshot_sha256: str
    origin: str

    def attempt_id(self, stage: str) -> str:
        """Derive the existing offline budget identity; does not grant funding."""
        return task_attempt_id(self.task_id, self.content_type, self.revision_id, stage)


def _snapshot(alias: str) -> str:
    # Only fixed internal aliases may be supplied. JSON types are explicit so
    # false, zero, null and missing are not silently treated as the same input.
    p = f"coalesce(nullif({alias}.payload_json,''),'{{}}')"
    fields = [f"{alias}.{col}" for col in
              ("task_type", "dedup_key", "source", "source_url", "trend_id", "title", "content_type")]
    for path in ("$.content", "$.news.content", "$.news.content_sha256", "$.news.source_key",
                 "$.news.title", "$.news.published_at", "$.news.url"):
        fields.extend([f"json_type({p},'{path}')", f"json_extract({p},'{path}')"])
    # Null snapshot means invalid legacy JSON; such a revision never issues
    # an attempt ID. The old raw payload remains untouched in tasks.
    return (f"case when json_valid({p}) then case when json_type({p})='object' "
            f"then json_array('task-material-v1',{','.join(fields)}) end end")


_NEW = _snapshot("NEW")
_OLD = _snapshot("OLD")
_CURRENT = _snapshot("t")
_TABLE = "task_content_revisions"


def _append(alias: str, origin: str, snapshot: str) -> str:
    return f"""INSERT INTO {_TABLE}(task_id,ordinal,revision_id,snapshot_json,origin)
    VALUES ({alias}.task_id,
            (SELECT coalesce(max(ordinal),0)+1 FROM {_TABLE} WHERE task_id={alias}.task_id),
            'r-' || lower(hex(randomblob(16))), {snapshot}, '{origin}')"""


# These definitions are installed in one authorized SQLite transaction. A
# partial or changed schema is an error, never silently repaired or reseeded.
_SCHEMA = {
    _TABLE: ("table", f"""CREATE TABLE {_TABLE} (
    task_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal > 0),
    revision_id TEXT NOT NULL UNIQUE,
    snapshot_json TEXT,
    origin TEXT NOT NULL CHECK(origin IN ('baseline','insert','change')),
    PRIMARY KEY(task_id, ordinal)
)"""),
    "task_content_revision_after_insert": ("trigger", f"""CREATE TRIGGER task_content_revision_after_insert
AFTER INSERT ON tasks
WHEN NOT EXISTS (SELECT 1 FROM {_TABLE} WHERE task_id=NEW.task_id)
  OR (SELECT snapshot_json FROM {_TABLE} WHERE task_id=NEW.task_id ORDER BY ordinal DESC LIMIT 1) IS NOT ({_NEW}) BEGIN
    {_append("NEW", "insert", _NEW)};
END"""),
    "task_content_revision_after_update": ("trigger", f"""CREATE TRIGGER task_content_revision_after_update
AFTER UPDATE OF task_type,dedup_key,source,source_url,trend_id,title,content_type,payload_json ON tasks
WHEN ({_OLD}) IS NOT ({_NEW}) BEGIN
    {_append("NEW", "change", _NEW)};
END"""),
    "task_content_revision_task_id_immutable": ("trigger", """CREATE TRIGGER task_content_revision_task_id_immutable
BEFORE UPDATE OF task_id ON tasks WHEN OLD.task_id IS NOT NEW.task_id BEGIN
    SELECT RAISE(ABORT,'task identity is immutable');
END"""),
    "task_content_revision_no_replace": ("trigger", f"""CREATE TRIGGER task_content_revision_no_replace
BEFORE INSERT ON {_TABLE} WHEN
    NEW.ordinal != (SELECT coalesce(max(ordinal),0)+1 FROM {_TABLE} WHERE task_id=NEW.task_id)
    OR EXISTS (SELECT 1 FROM {_TABLE} WHERE revision_id=NEW.revision_id)
    OR (NEW.origin='change' AND NEW.ordinal=1)
    OR (NEW.origin='baseline' AND NEW.ordinal!=1)
    OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.task_id=NEW.task_id
                   AND ({_CURRENT}) IS NEW.snapshot_json)
    OR EXISTS (SELECT 1 FROM {_TABLE} WHERE task_id=NEW.task_id
               AND ordinal=NEW.ordinal-1 AND snapshot_json IS NEW.snapshot_json) BEGIN
    SELECT RAISE(ABORT,'task revision history cannot be replaced or invented');
END"""),
    "task_content_revision_no_update": ("trigger", f"""CREATE TRIGGER task_content_revision_no_update
BEFORE UPDATE ON {_TABLE} BEGIN
    SELECT RAISE(ABORT,'task revision history is append-only');
END"""),
    "task_content_revision_no_delete": ("trigger", f"""CREATE TRIGGER task_content_revision_no_delete
BEFORE DELETE ON {_TABLE} BEGIN
    SELECT RAISE(ABORT,'task revision history is append-only');
END"""),
}


def schema_ready(conn) -> bool:
    marks = ",".join("?" for _ in _SCHEMA)
    rows = conn.execute(f"SELECT name,type,sql FROM sqlite_master WHERE name IN ({marks})",
                        tuple(_SCHEMA)).fetchall()
    if not rows:
        return False
    found = {r[0]: (r[1], r[2]) for r in rows}
    if found != _SCHEMA:
        raise TaskRevisionError("task revision schema is incomplete or changed; inspect before repair")
    return True


def install(conn) -> None:
    """Caller must already own the authorized queue write transaction."""
    if not conn.in_transaction:
        raise TaskRevisionError("task revision installation requires an active transaction")
    if schema_ready(conn):
        return
    for _, sql in _SCHEMA.values():
        conn.execute(sql)
    # Existing tasks receive one explicit migration baseline, not fabricated
    # historical revisions. The original tasks and their status are unchanged.
    conn.execute(f"""INSERT INTO {_TABLE}(task_id,ordinal,revision_id,snapshot_json,origin)
        SELECT t.task_id,1,'r-' || lower(hex(randomblob(16))),{_CURRENT},'baseline'
        FROM tasks AS t""")


def _strict_json(raw):
    return json.loads(raw, object_pairs_hook=_unique_payload_keys,
                      parse_constant=_reject_payload_constant, parse_float=_finite_payload_float)


def read(conn, task_id: str) -> Optional[TaskContentRevision]:
    """One SQLite statement reads current material and its newest revision."""
    if not schema_ready(conn):
        raise TaskRevisionError("task revision schema has not been installed")
    row = conn.execute(f"""SELECT t.task_id,t.content_type,t.payload_json,
        {_CURRENT} AS current_snapshot,r.ordinal,r.revision_id,r.snapshot_json,r.origin,
        (SELECT count(*) FROM {_TABLE} h WHERE h.task_id=t.task_id) AS history_count
        FROM tasks t LEFT JOIN {_TABLE} r ON r.task_id=t.task_id
        WHERE t.task_id=? ORDER BY r.ordinal DESC LIMIT 1""", (task_id,)).fetchone()
    if row is None:
        return None
    tid, kind, payload_raw, current, ordinal, revision_id, saved, origin, count = row
    if (type(ordinal) is not int or ordinal < 1 or count != ordinal
            or not isinstance(revision_id, str) or not re.fullmatch(r"r-[0-9a-f]{32}", revision_id)
            or origin not in ("baseline", "insert", "change")
            or not isinstance(saved, str) or saved != current):
        raise TaskRevisionError("current material and revision history disagree")
    try:
        payload = _strict_json(payload_raw if payload_raw not in (None, "") else "{}")
        if not isinstance(payload, dict) or "_raw" in payload or "_value" in payload:
            raise ValueError("payload must be a verified object, not a corruption wrapper")
        for key in ("content", "news"):
            if payload.get(key) is not None and not isinstance(payload[key], dict):
                raise ValueError("material block must be an object")
        declared = (payload.get("content") or {}).get("content_type")
        if kind and declared and kind != declared:
            raise ValueError("draft and task content type disagree")
        snapshot = _strict_json(saved)
        canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise TaskRevisionError("invalid task material; cannot issue revision identity") from exc
    return TaskContentRevision(tid, ordinal, revision_id, kind,
                               hashlib.sha256(canonical).hexdigest(), origin)
