"""Connect a completed audit to the exact committed queue revision."""
import hashlib
import os
import tempfile
from pathlib import Path

from .models import canonical_json, compute_content_hash
from .audit_recorder import _safe


def _receipt(recorder, revision, record):
    if (not isinstance(record, dict) or revision is None
            or record.get("content_id") != revision.task_id
            or record.get("content_type") != revision.content_type
            or type(record.get("version")) is not int or record["version"] < 1
            or record.get("completed") is not True or record.get("final_decision") != "PASS"
            or not isinstance(record.get("_audit"), dict)
            or record["_audit"].get("commit_policy") != "record_index_v1"):
        raise ValueError("missing committed review")
    digest = hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()
    path = Path(recorder.root) / _safe(revision.task_id) / (".binding-" + digest)
    data = ["task-review-v1", digest, revision.task_id, revision.revision_id,
            revision.ordinal, revision.snapshot_sha256]
    return path, (canonical_json(data) + "\n").encode("utf-8")


def bind_review(recorder, queue, source, target, outcome):
    """Only the generation pipeline calls this after its conditional queue write."""
    from .release_gate import _DictDraft
    task = queue.get_task(source.task_id)
    if (task is None or task.status != "CONTENT_GENERATED" or target.task_id != source.task_id
            or target.ordinal not in (source.ordinal, source.ordinal + 1)
            or (target.ordinal == source.ordinal and target != source)
            or queue.get_content_revision(source.task_id) != target
            or not outcome.releases or not outcome.audit_path):
        raise ValueError("review target is stale or incomplete")
    sha = compute_content_hash(_DictDraft(task.payload["content"]))
    record = recorder.latest_matching(task.task_id, sha)
    if (not record or outcome.sha256 != sha or record.get("content_sha256") != sha
            or record.get("input_revision_id") != source.revision_id
            or canonical_json({k: v for k, v in record.items() if k != "_audit"})
            != canonical_json(outcome.record.to_dict())):
        raise ValueError("stored draft or audit differs from the reviewed result")
    path, raw = _receipt(recorder, target, record)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".pending-binding-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(name, path)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def matches(recorder, revision, record):
    try:
        path, raw = _receipt(recorder, revision, record)
        return (not path.is_symlink() and path.is_file()
                and path.stat().st_size == len(raw) and path.read_bytes() == raw)
    except (AttributeError, OSError, TypeError, ValueError, RecursionError):
        return False
