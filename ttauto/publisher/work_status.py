"""发布后真实作品状态核验。

官方要求（TASKS.md「阶段 4 — 真实发布」第二项原文）：
    「发布后真实作品状态核验（结果未知标记 UNKNOWN，禁止盲目重试）」

本模块只解析夹具或已经拿到的回执，不发起网络请求，不调用真实发布器，
不打开创作者后台。状态不明就不能当成功，也不能自动连发或重试。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Union

from ..queue import status as st
from ..queue.status import InvalidTransitionError

logger = logging.getLogger("ttauto.publisher.work_status")

WORK_PUBLISHED = "PUBLISHED"
WORK_FAILED = "FAILED"
WORK_UNKNOWN = "UNKNOWN"

# 本模块永不把「已执行真实发布」置为 True。
real_publish_executed = False

SUCCESS_STATUSES = frozenset({"PUBLISHED"})
FAILURE_STATUSES = frozenset({"FAILED", "FAILURE", "ERROR", "REJECTED", "FAIL"})
UNKNOWN_HINT_STATUSES = frozenset({
    "UNKNOWN", "TIMEOUT", "TIMED_OUT", "PENDING", "UNAVAILABLE",
    "UNPARSEABLE", "AMBIGUOUS", "",
})


class WorkStatusError(Exception):
    """作品状态核验错误。"""


class WorkStatusRetryForbidden(WorkStatusError):
    """结果未知或任务已是 UNKNOWN 时，禁止盲目重试。"""


@dataclass
class WorkStatusResult:
    status: str
    ok: bool
    verified: bool
    retry_allowed: bool
    message: str
    remote_id: Optional[str] = None
    published_at: Optional[str] = None
    reason_code: str = ""
    source: str = "fixture"
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_unknown(self) -> bool:
        return self.status == WORK_UNKNOWN

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "ok": self.ok,
            "verified": self.verified,
            "retry_allowed": self.retry_allowed,
            "message": self.message,
            "remote_id": self.remote_id,
            "published_at": self.published_at,
            "reason_code": self.reason_code,
            "source": self.source,
            "extra": dict(self.extra),
        }


def _unknown(message: str, reason_code: str, *, extra: Optional[Dict[str, Any]] = None,
             source: str = "fixture") -> WorkStatusResult:
    return WorkStatusResult(
        status=WORK_UNKNOWN,
        ok=False,
        verified=False,
        retry_allowed=False,
        message=message,
        reason_code=reason_code,
        source=source,
        extra=dict(extra or {}),
    )


def _norm_status(raw: Any) -> str:
    return str(raw or "").strip().upper()


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate receipt field")
    return obj


def _field(receipt, names, *, numeric=False, upper=False):
    values = set()
    for name in names:
        value = receipt.get(name)
        if value is None or value == "":
            continue
        if numeric and type(value) is int and value > 0:
            value = str(value)
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError("invalid receipt field")
        values.add(value.strip().upper() if upper else value.strip())
    if len(values) > 1:
        raise ValueError("conflicting receipt aliases")
    return next(iter(values), None)


def parse_platform_receipt(receipt: Any, *, source: str = "fixture") -> WorkStatusResult:
    """把平台回执 / 夹具解析为作品状态。无法认定成功或失败时标记 UNKNOWN。"""
    if receipt is None:
        return _unknown("缺少平台回执，结果未知", "missing_receipt", source=source)
    if isinstance(receipt, (bytes, bytearray)):
        try:
            receipt = receipt.decode("utf-8")
        except UnicodeError:
            return _unknown("回执字节无法解码，结果未知", "unparseable", source=source)
    if isinstance(receipt, str):
        text = receipt.strip()
        if not text:
            return _unknown("回执为空，结果未知", "empty_receipt", source=source)
        try:
            receipt = json.loads(text, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            return _unknown("回执不可解析，结果未知", "unparseable", source=source)
    if not isinstance(receipt, dict):
        return _unknown("回执类型无法识别，结果未知", "unparseable", source=source)

    if receipt.get("dry_run"):
        return _unknown("演练回执不能证明发布", "dry_run_not_published", source=source)
    try:
        status = _field(receipt, ("status", "work_status", "platform_status", "publish_status"),
                        upper=True) or ""
        remote_id = _field(receipt, ("remote_id", "item_id", "gid"), numeric=True)
        published_at = _field(receipt, ("published_at", "publish_time"))
    except ValueError:
        return _unknown("回执字段无效或相互矛盾", "ambiguous", source=source)
    ok_field = receipt.get("ok")

    if status in {"TIMEOUT", "TIMED_OUT"}:
        return _unknown("平台回执超时，结果未知", "timeout", source=source,
                        extra={"raw_status": status})
    if status == "PENDING":
        return _unknown("平台无明确终态（PENDING），结果未知", "no_clear_status",
                        source=source, extra={"raw_status": status})
    if status in {"UNKNOWN", "UNAVAILABLE", "UNPARSEABLE", "AMBIGUOUS"}:
        return _unknown("平台回执声明结果未知", "unknown_status", source=source,
                        extra={"raw_status": status})

    if status in SUCCESS_STATUSES:
        if ((ok_field is not None and ok_field is not True) or receipt.get("error")
                or receipt.get("verified", True) is not True or receipt.get("retry_allowed", False) is not False):
            return _unknown(
                "成功标记与回执字段冲突，按未知处理",
                "ambiguous", source=source, extra={"raw_status": status},
            )
        if (not published_at or not remote_id or remote_id == "0"
                or any(c.isspace() for c in remote_id)):
            return _unknown(
                "声称成功但缺少 published_at / remote_id，不能当成功",
                "missing_receipt_fields", source=source, extra={"raw_status": status},
            )
        try:
            if datetime.fromisoformat(published_at).utcoffset() is None:
                raise ValueError
        except ValueError:
            return _unknown("发布时间无效或缺少时区", "invalid_publish_time", source=source)
        return WorkStatusResult(
            status=WORK_PUBLISHED,
            ok=True,
            verified=True,
            retry_allowed=False,
            message="平台回执确认发布成功",
            remote_id=remote_id,
            published_at=published_at,
            reason_code="success_receipt",
            source=source,
        )

    if status in FAILURE_STATUSES:
        if ok_field is not None and ok_field is not False:
            return _unknown("失败回执与成功标记冲突", "ambiguous", source=source)
        err = receipt.get("error") or receipt.get("message") or receipt.get("reason") or "平台回执确认失败"
        return WorkStatusResult(
            status=WORK_FAILED,
            ok=False,
            verified=False,
            retry_allowed=False,
            message=str(err),
            remote_id=remote_id,
            published_at=published_at,
            reason_code="failure_receipt",
            source=source,
        )

    if not status:
        return _unknown("平台回执无明确状态，结果未知", "missing_status", source=source)

    return _unknown(
        f"无法识别的平台状态 {status!r}，按未知处理",
        "unrecognized_status", source=source, extra={"raw_status": status},
    )


def interpret_publish_result(result: Any) -> WorkStatusResult:
    """从 PublishResult 或字典中提取回执并核验。dry_run 不得标为已发布。"""
    if result is None:
        return _unknown("缺少发布结果，结果未知", "missing_result", source="result")

    if isinstance(result, dict):
        dry_run = bool(result.get("dry_run"))
        extra = result.get("extra") if isinstance(result.get("extra"), dict) else {}
        status = result.get("status")
        remote_id = result.get("remote_id")
        ok = result.get("ok")
    else:
        dry_run = bool(getattr(result, "dry_run", False))
        extra = getattr(result, "extra", None)
        extra = extra if isinstance(extra, dict) else {}
        status = getattr(result, "status", None)
        remote_id = getattr(result, "remote_id", None)
        ok = getattr(result, "ok", None)

    if dry_run or _norm_status(status) == "DRY_RUN":
        return _unknown(
            "dry_run 模式未实际发布，不能核验真实作品状态",
            "dry_run_not_published",
            source="dry_run",
        )

    receipts = [extra[k] for k in ("receipt", "platform_receipt", "work_status_fixture")
                if k in extra]
    if isinstance(result, dict) and "receipt" in result:
        receipts.append(result["receipt"])
    if len(receipts) > 1:
        return _unknown("收到多份回执，需人工核对", "ambiguous", source="result_receipt")
    if receipts:
        parsed = parse_platform_receipt(receipts[0], source="result_receipt")
        if parsed.verified and (remote_id is not None and str(remote_id).strip() != parsed.remote_id
                                or _norm_status(status) in FAILURE_STATUSES):
            return _unknown("作品编号或结果状态与回执冲突", "ambiguous", source="result_receipt")
        return parsed

    # 没有单独回执时，尝试把结果本身当作回执字段集合
    synthetic = dict(result) if isinstance(result, dict) else {
        "status": status, "ok": ok, "remote_id": remote_id,
        "published_at": getattr(result, "published_at", None)}
    if not synthetic.get("published_at"):
        synthetic["published_at"] = extra.get("published_at")
    return parse_platform_receipt(synthetic, source="result_fields")


def can_auto_retry(*, task_status: str, work_status: Optional[str] = None) -> bool:
    """自动重试门闩。

    任务已是 UNKNOWN，或核验结果为 UNKNOWN 时永远 False。
    本模块不发起自动连发：即使结果是明确失败，也不从这里自动再发。
    """
    ts = (task_status or "").strip().upper()
    ws = (work_status or "").strip().upper()
    if ts == WORK_UNKNOWN or ws == WORK_UNKNOWN:
        return False
    return False


def refuse_blind_retry(*, task_status: str, work_status: Optional[str] = None) -> None:
    if can_auto_retry(task_status=task_status, work_status=work_status):
        return
    raise WorkStatusRetryForbidden(
        f"禁止盲目重试：task_status={task_status!r}, work_status={work_status!r}"
        "（结果未知必须保持 UNKNOWN，不得自动连发）"
    )


def apply_work_status(
    queue: Any,
    task_id: str,
    result: Union[WorkStatusResult, Any],
    *,
    publisher: Any = None,
) -> Any:
    """把核验结果落到任务状态。不调用发布器，不自动重试。"""
    if real_publish_executed:
        # 防御：本模块不得被置位；若被置位说明有外部错误，仍然不发。
        logger.error("real_publish_executed 意外为 True，拒绝继续")
        raise WorkStatusError("real_publish_executed 必须保持 False")

    if isinstance(result, WorkStatusResult):
        result = result.to_dict()
    if isinstance(result, dict) and "reason_code" in result and "retry_allowed" in result:
        if (result.get("retry_allowed") is not False or
                (_norm_status(result.get("status")) in SUCCESS_STATUSES and
                 (result.get("verified") is not True or result.get("ok") is not True))):
            result = _unknown("缺少可核验的终态", "ambiguous")
        else:
            result = parse_platform_receipt(result, source="checked_result")
    else:
        result = interpret_publish_result(result)

    task = queue.get_task(task_id)
    if task is None:
        raise WorkStatusError(f"任务不存在：{task_id}")

    current = str(getattr(task, "status", "") or "")
    # 已是 UNKNOWN：不得盲目重试，也不得自动改写成成功 / 失败。
    if current == st.UNKNOWN:
        refuse_blind_retry(task_status=current, work_status=result.status)
        raise WorkStatusRetryForbidden(
            f"任务 {task_id} 已是 UNKNOWN，禁止盲目重试或自动改写状态"
        )

    payload = {
        "publish": {
            "status": result.status,
            "ok": result.ok,
            "verified": result.verified,
            "retry_allowed": result.retry_allowed,
            "message": result.message,
            "remote_id": result.remote_id,
            "published_at": result.published_at,
            "reason_code": result.reason_code,
            "source": result.source,
            "real_publish_executed": False,
        }
    }
    error = None if result.status == WORK_PUBLISHED else result.message

    try:
        updated = queue.update_status(
            task_id,
            result.status,
            error=error,
            payload=payload,
            clear_claim=True,
        )
    except InvalidTransitionError as exc:
        raise WorkStatusError(
            f"无法把任务 {task_id} 从 {current} 落到作品状态 {result.status}：{exc}"
        ) from exc

    if publisher is not None and hasattr(publisher, "publish"):
        # 核验路径明确禁止再调用发布器；这里只做存在性检查，绝不调用。
        logger.info("apply_work_status 已忽略传入的 publisher，不会调用 publish()")

    return updated


__all__ = [
    "WORK_PUBLISHED",
    "WORK_FAILED",
    "WORK_UNKNOWN",
    "real_publish_executed",
    "WorkStatusError",
    "WorkStatusRetryForbidden",
    "WorkStatusResult",
    "parse_platform_receipt",
    "interpret_publish_result",
    "can_auto_retry",
    "refuse_blind_retry",
    "apply_work_status",
]
