"""任务数据模型。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .status import validate_status


def _unique_payload_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("任务数据包含重复字段")
        result[key] = value
    return result


def _reject_payload_constant(value):
    raise ValueError("任务数据包含非有限数值")


def _finite_payload_float(value):
    number = float(value)
    if not -float("inf") < number < float("inf"):
        raise ValueError("任务数据包含非有限数值")
    return number


@dataclass
class Task:
    task_id: str
    task_type: str
    dedup_key: str
    status: str = "COLLECTED"
    source: Optional[str] = None
    source_url: Optional[str] = None
    trend_id: Optional[str] = None
    title: Optional[str] = None
    content_type: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    attempts: int = 0
    last_error: Optional[str] = None
    claimed_at: Optional[str] = None
    claimed_by: Optional[str] = None
    committed_revision: Any = field(default=None, repr=False, compare=False)

    @property
    def payload_json(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _payload_from_row(text: Optional[str]) -> Dict[str, Any]:
        if not text:
            return {}
        try:
            data = json.loads(text, object_pairs_hook=_unique_payload_keys,
                              parse_constant=_reject_payload_constant,
                              parse_float=_finite_payload_float)
        except (TypeError, ValueError, OverflowError, RecursionError):
            return {"_raw": text}
        return data if isinstance(data, dict) else {"_value": data}

    @classmethod
    def from_row(cls, row: Any) -> "Task":
        d = dict(row)
        return cls(
            task_id=d["task_id"],
            task_type=d["task_type"],
            dedup_key=d["dedup_key"],
            status=validate_status(d["status"]),
            source=d.get("source"),
            source_url=d.get("source_url"),
            trend_id=d.get("trend_id"),
            title=d.get("title"),
            content_type=d.get("content_type"),
            payload=cls._payload_from_row(d.get("payload_json")),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at"),
            attempts=int(d.get("attempts") or 0),
            last_error=d.get("last_error"),
            claimed_at=d.get("claimed_at"),
            claimed_by=d.get("claimed_by"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "dedup_key": self.dedup_key,
            "status": self.status,
            "source": self.source,
            "source_url": self.source_url,
            "trend_id": self.trend_id,
            "title": self.title,
            "content_type": self.content_type,
            "payload": self.payload,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "claimed_at": self.claimed_at,
            "claimed_by": self.claimed_by,
        }
