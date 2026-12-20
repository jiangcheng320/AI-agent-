"""§14 审核证据与审计：**append-only，永不覆盖历史。**

为什么不用数据库表：
    R-01 已经证明这个库没有迁移机制，加列会直接砸掉现有 98 行数据。
    更重要的是，``update_status`` 会把 ``payload_json`` 整体回写，
    同一键会被覆盖 —— 现网 ``03dbc430`` 的旧 ``rights_check`` 就是这样消失的。
    所以审核记录必须落到**独立文件**，写入方式只能是"新建"，不能是"改写"。

落盘结构::

    data/review/<content_id>/v001-20261101T001500-a1b2c3.json
    data/review/index.jsonl          # 一行一条索引，只追加
    data/review/<content_id>/v001-20261101T001500-a1b2c3.json.committed
                                     # 新记录完整写入凭证，只建不改

同一条内容被审 N 次就有 N 个文件。想追"这条为什么被拒"，直接读目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Iterable, List, Optional

from .models import ReviewRecord

_INDEX_LOCK = threading.Lock()
_COMMIT_POLICY = "record_index_v1"
_CLAIM_POLICY_BYTES = (_COMMIT_POLICY + "\n").encode("ascii")


@dataclass
class AuditEntry:
    content_id: str
    version: int
    path: str
    sha256: str
    decision: str
    written_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_id": self.content_id,
            "version": self.version,
            "path": self.path,
            "sha256": self.sha256,
            "decision": self.decision,
            "written_at": self.written_at,
        }


class AuditRecorder:
    """把审核记录写进不可变文件。"""

    def __init__(self, root: str | Path, *, timezone: str = "Asia/Shanghai") -> None:
        self.root = Path(root)
        self.timezone = timezone
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.jsonl"

    # ------------------------------------------------------------------ 写
    def write(self, record: ReviewRecord) -> AuditEntry:
        """写入一条审核记录。**绝不覆盖、绝不删除旧记录。**

        D-067（负责人 12-04 16:20，方案 b）：文件名版本号不再取调用方的 ``record.version``
        （revision_round 推出来的），而是**同一内容哈希已有最大版本 + 1**（单调递增）。
        先用独占创建（``O_CREAT|O_EXCL``）占住 ``.v{N}-{哈希}.claim``，占不到就重取；
        目录读不了、已有文件名解析不了、旧记录读不了 → 抛 :class:`AuditVersionError`，不写
        （编排器把写审计失败转成 BLOCKED，失败关闭）。调用方传入的版本保留在 ``_audit.requested_version``。
        """
        cid = _safe(record.content_id)
        folder = self.root / cid
        folder.mkdir(parents=True, exist_ok=True)

        ts = (record.review_time or "").replace(":", "").replace("-", "")
        ts = ts.replace("+0800", "").replace("T", "T") or "unknown"
        sha = str(record.content_sha256 or "")
        version, claim = self._claim_next_version(folder, sha)
        base = f"v{version:03d}-{ts}-{sha[:6]}"
        path = folder / f"{base}.json"

        payload = record.to_dict()
        payload["version"] = version
        payload["_audit"] = {
            "append_only": True,
            "note": "本文件只写一次；任何复审都会生成新文件，不修改本文件",
            "version_policy": "D-067: 同一内容哈希已有最大版本+1（独占占号）",
            "requested_version": int(record.version),
            "version_claim": claim.name,
            "commit_policy": _COMMIT_POLICY,
        }
        # A claim reserves the version even if any later write fails. A record
        # is not release evidence until its index line and completion marker exist.
        record_bytes = (json.dumps(payload, ensure_ascii=False, indent=2,
                                   sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        with open(path, "xb") as fh:
            fh.write(record_bytes)
            fh.flush()
            os.fsync(fh.fileno())

        entry = AuditEntry(
            content_id=record.content_id, version=version,
            path=str(path), sha256=record.content_sha256,
            decision=record.final_decision, written_at=record.review_time,
        )
        index_bytes = (json.dumps(entry.to_dict(), ensure_ascii=False,
                                  allow_nan=False) + "\n").encode("utf-8")
        with _INDEX_LOCK:
            with open(self.index_path, "ab") as fh:
                fh.write(index_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            # Even a successful append cannot repair a previously torn index.
            # Do not acknowledge a write whose exact line cannot be read back.
            try:
                matched = self._matching_index_line(payload, path)
            except (ValueError, OverflowError, RecursionError) as exc:
                raise AuditVersionError("审核索引无法解析，拒绝提交") from exc
            if matched != index_bytes:
                raise AuditVersionError("审核索引无法确认唯一完整写入")
        self._publish_commit(path, record_bytes, index_bytes)
        record.version = version      # only acknowledge the version after commit
        return entry

    @staticmethod
    def _publish_commit(path: Path, record_bytes: bytes, index_bytes: bytes) -> None:
        """Publish a synced, immutable marker without overwriting an existing one."""
        marker = path.with_suffix(".json.committed")
        fd, temp_name = tempfile.mkstemp(prefix=".audit-commit-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(_commit_bytes(record_bytes, index_bytes))
                fh.flush()
                os.fsync(fh.fileno())
            # Same directory: link exposes only the fully written marker and
            # refuses an existing target. Unsupported filesystems fail closed.
            os.link(temp_name, marker)
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass  # abandoned staging file is not release evidence

    # ------------------------------------------------------------------ D-067 版本分配
    def _existing_versions(self, folder: Path, sha: str) -> List[int]:
        """同一内容哈希已有的全部版本号（审核记录文件 + 占号文件）。任何不确定一律抛错。"""
        try:
            names = [p.name for p in folder.iterdir()]
        except OSError as exc:
            raise AuditVersionError(f"读取审核记录目录失败：{type(exc).__name__}: {exc}") from exc
        out: List[int] = []
        for name in names:
            m = _CLAIM_RE.match(name)
            if m and m.group(2) == sha:
                out.append(int(m.group(1)))
        claimed = set(out)
        for name in names:
            if _CLAIM_RE.match(name):
                continue
            if name.startswith(".") or not (name.startswith("v") and name.endswith(".json")):
                continue
            m = _RECORD_RE.match(name)
            if not m:
                raise AuditVersionError(f"已有审核记录文件名无法解析版本：{name}")
            prefix = m.group(3)
            if prefix is not None and prefix != sha[:len(prefix)]:
                continue          # 文件名里的哈希前缀不同 → 一定不是同一内容
            if int(m.group(1)) in claimed:
                continue          # 该版本已由本哈希的占号文件计入（新式记录写入前必先占号）
            try:
                data = json.loads((folder / name).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AuditVersionError(f"读取已有审核记录失败：{name}: {type(exc).__name__}") from exc
            if not isinstance(data, dict):
                raise AuditVersionError(f"已有审核记录结构不符：{name}")
            if str(data.get("content_sha256") or "") == sha:
                out.append(int(m.group(1)))
        return out

    def _claim_next_version(self, folder: Path, sha: str):
        if not _SHA_OK.match(sha):
            raise AuditVersionError(f"内容哈希格式不符，无法分配版本：{sha[:16]!r}")
        for _ in range(_MAX_CLAIM_TRIES):
            version = max(self._existing_versions(folder, sha), default=0) + 1
            claim = folder / f".v{version:03d}-{sha}.claim"
            try:
                fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                continue          # 被并发写占了 → 重取
            except OSError as exc:
                raise AuditVersionError(f"占号失败：{type(exc).__name__}: {exc}") from exc
            # Legacy D-067 claims were empty. New claims carry a policy
            # independently of the record, so dropping its flag cannot downgrade it.
            with os.fdopen(fd, "wb") as fh:
                fh.write(_CLAIM_POLICY_BYTES)
                fh.flush()
                os.fsync(fh.fileno())
            return version, claim
        raise AuditVersionError(f"连续 {_MAX_CLAIM_TRIES} 次占号冲突，放弃写入")

    # ------------------------------------------------------------------ 读
    def history(self, content_id: str) -> List[Dict[str, Any]]:
        folder = self.root / _safe(content_id)
        if not folder.is_dir():
            return []
        out: List[Dict[str, Any]] = []
        for p in sorted(folder.glob("v*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def latest(self, content_id: str) -> Optional[Dict[str, Any]]:
        items = self.history(content_id)
        return items[-1] if items else None

    def latest_matching(self, content_id: str, sha256: str) -> Optional[Dict[str, Any]]:
        """发布闸门专用读取：无法确定最新匹配记录时不得回退旧结论。"""
        if not isinstance(sha256, str) or not sha256:
            return None
        folder = self.root / _safe(content_id)
        if folder.is_symlink():
            return None
        latest = None
        claims = {}
        records = {}
        try:
            for p in folder.iterdir():
                claim = _CLAIM_RE.fullmatch(p.name)
                if claim and claim.group(2) == sha256:
                    if p.is_symlink() or not p.is_file():
                        return None
                    claimed_version = int(claim.group(1))
                    if claimed_version < 1 or claimed_version in claims:
                        return None
                    claims[claimed_version] = p.name
                    continue
                if not (p.name.startswith("v") and p.name.endswith(".json")):
                    continue
                match = _RECORD_RE.fullmatch(p.name)
                if not match or p.is_symlink() or not p.is_file():
                    return None
                raw = p.read_bytes()
                item = json.loads(raw.decode("utf-8"),
                                  object_pairs_hook=_unique_audit_keys,
                                  parse_constant=_reject_audit_constant,
                                  parse_float=_finite_audit_float)
                version = int(match.group(1))
                if (not isinstance(item, dict) or item.get("content_id") != content_id
                        or type(item.get("version")) is not int or item["version"] != version
                        or version < 1 or not isinstance(item.get("content_sha256"), str)
                        or not item["content_sha256"]):
                    return None
                prefix = match.group(3)
                if prefix is not None and not item["content_sha256"].startswith(prefix):
                    return None
                if item["content_sha256"] != sha256:
                    continue
                if (type(item.get("completed")) is not bool
                        or not isinstance(item.get("final_decision"), str)
                        or not isinstance(item.get("blocking_reasons", []), list)):
                    return None
                if version in records:
                    return None
                records[version] = item
                key = (version, p.name)
                if latest is None or key > latest[0]:
                    latest = (key, item, raw, p)
        except (OSError, ValueError, OverflowError, RecursionError):
            return None
        if latest is None or max(claims, default=0) > latest[0][0]:
            return None
        for version, item in records.items():
            # Legacy records without a claim are allowed, but a claimed version
            # cannot be satisfied by an unbound legacy payload.
            if "_audit" in item or version in claims:
                audit = item.get("_audit")
                if (not isinstance(audit, dict) or audit.get("append_only") is not True
                        or version not in claims or audit.get("version_claim") != claims[version]):
                    return None
        _, item, raw, path = latest
        version = item["version"]
        if version in claims:
            try:
                claim_path = folder / claims[version]
                policy = claim_path.read_bytes()
                marker = path.with_suffix(".json.committed")
                audit = item["_audit"]
                index_bytes = self._matching_index_line(item, path)
                if index_bytes is None:
                    return None
                if policy == _CLAIM_POLICY_BYTES:
                    if (audit.get("commit_policy") != _COMMIT_POLICY
                            or marker.is_symlink() or not marker.is_file()
                            or marker.read_bytes() != _commit_bytes(raw, index_bytes)):
                        return None
                elif policy == b"":
                    # Historic D-067 records have no commit marker; a complete
                    # unique index line is the best available historic evidence.
                    if "commit_policy" in audit or marker.exists() or marker.is_symlink():
                        return None
                else:
                    return None
            except (OSError, ValueError, OverflowError, RecursionError):
                return None
        return item

    def _matching_index_line(self, item: Dict[str, Any], path: Path) -> Optional[bytes]:
        """Match exactly one complete index entry; tolerate a relocated review root."""
        if self.index_path.is_symlink() or not self.index_path.is_file():
            return None
        found = None
        with open(self.index_path, "rb") as fh:
            for raw in fh:
                if not raw.endswith(b"\n"):
                    return None  # torn line (even valid JSON without its terminator)
                if not raw.strip():
                    continue
                entry = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_audit_keys,
                                   parse_constant=_reject_audit_constant,
                                   parse_float=_finite_audit_float)
                if not isinstance(entry, dict):
                    return None
                if (entry.get("content_id") != item["content_id"]
                        or entry.get("sha256") != item["content_sha256"]):
                    continue
                if type(entry.get("version")) is not int:
                    return None
                if entry["version"] != item["version"]:
                    continue
                source = entry.get("path")
                if (found is not None or not isinstance(source, str)
                        or PureWindowsPath(source).name != path.name
                        or PureWindowsPath(source).parent.name != path.parent.name
                        or entry.get("decision") != item["final_decision"]
                        or entry.get("written_at") != item.get("review_time")):
                    return None
                found = raw
        return found

    def index_entries(self) -> List[Dict[str, Any]]:
        if not self.index_path.is_file():
            return []
        out = []
        for line in self.index_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def stats(self) -> Dict[str, Any]:
        entries = self.index_entries()
        by_decision: Dict[str, int] = {}
        for e in entries:
            d = str(e.get("decision") or "")
            by_decision[d] = by_decision.get(d, 0) + 1
        return {
            "root": str(self.root),
            "records": len(entries),
            "by_decision": by_decision,
            "contents": len({e.get("content_id") for e in entries}),
        }


def _commit_bytes(record_bytes: bytes, index_bytes: bytes) -> bytes:
    return (_CLAIM_POLICY_BYTES + hashlib.sha256(record_bytes).hexdigest().encode("ascii")
            + b"\n" + hashlib.sha256(index_bytes).hexdigest().encode("ascii") + b"\n")


def _unique_audit_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("审核记录含重复字段")
        result[key] = value
    return result


def _reject_audit_constant(value):
    raise ValueError("审核记录含非有限数值")


def _finite_audit_float(value):
    number = float(value)
    if not -float("inf") < number < float("inf"):
        raise ValueError("审核记录含非有限数值")
    return number


def _safe(name: str) -> str:
    keep = []
    for ch in str(name or "unknown"):
        keep.append(ch if (ch.isalnum() or ch in "-_") else "_")
    return "".join(keep)[:64] or "unknown"


class AuditVersionError(RuntimeError):
    """D-067：审核记录版本无法安全分配（读不到旧版本 / 文件名解析不了 / 占号失败）→ 不写。"""


#: 审核记录文件名：v<版本>-<时间>[-<哈希前 6 位>][-<旧式去重后缀>].json
_RECORD_RE = re.compile(r"^v(\d{1,9})-([^-]+)(?:-([0-9A-Za-z]*))?(?:-(\d+))?\.json$")
#: 占号文件：.v<版本>-<完整内容哈希>.claim（只建不删）
_CLAIM_RE = re.compile(r"^\.v(\d{1,9})-([0-9a-fA-F]*)\.claim$")
_SHA_OK = re.compile(r"^[0-9a-fA-F]*$")
_MAX_CLAIM_TRIES = 64


__all__ = ["AuditRecorder", "AuditEntry", "AuditVersionError"]
