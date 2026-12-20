"""补图晋级：只处理 QUALITY_PASSED 稿，按 task_id 登记 AI 自有图后重审并决定是否进入 READY。

直接调用 illustrator，不走 apply_article_art_priority，不用抖音或网络图。
内容哈希变化则重新审核，不得沿用旧审核记录放行。全部通过才 QUALITY_PASSED→READY，
否则保持原状态并给出原因。遵守 db_guard / 写库授权。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from content_quality.algorithm_boundary import explicit_ai_label_ok
from content_quality.license_policy import structured_publish_candidate
from content_quality.license_binding import compute_sha256
from ttauto.media.secret_redact import redact_obj
from ttauto.queue.status import QUALITY_PASSED, READY


def media_key_of(task: Any) -> str:
    return str(getattr(task, "trend_id", "") or "") or str(getattr(task, "task_id", "") or "")


_NO_PAYLOAD = object()


def evaluate_media(registry: Any, key: str, *, payload: Any = _NO_PAYLOAD) -> Dict[str, Any]:
    """与放行闸门同一口径：同一 key 下必须全部是可发布候选；残留 unknown 则整组不过。

    D-059 第 2 项：跳过 superseded 素材；稿件当前引用的每一张须在本键下存在且不是 superseded。
    不传 ``payload``（旧调用方）时视为「不知道引用了哪张」：同键下只要有 superseded 素材就失败关闭。
    """
    out: Dict[str, Any] = {
        "media_ok": False,
        "license_ok": False,
        "asset_count": 0,
        "reasons": [],
        "assets": [],
    }
    if registry is None or not key:
        out["reasons"].append("没有素材登记表或查询键为空")
        return out
    try:
        records = list(registry.list_by_trend(str(key)))
    except Exception as exc:  # noqa: BLE001
        out["reasons"].append(redact_obj(f"读取素材失败：{type(exc).__name__}: {exc}"))
        return out
    from ttauto.media.supersede import select_assets

    records, ref_problems = select_assets(
        records, None if payload is _NO_PAYLOAD else payload)
    if ref_problems:
        out["asset_count"] = len(records)
        out["reasons"].extend(ref_problems)
        return out
    out["asset_count"] = len(records)
    if not records:
        out["reasons"].append(f"键 {key} 下没有已登记素材")
        return out

    probe = getattr(registry, "available_license_columns", None)
    license_columns = None
    if callable(probe):
        try:
            license_columns = probe()
        except Exception:  # noqa: BLE001
            license_columns = None

    assets: List[Dict[str, Any]] = []
    for a in records:
        rec = {
            "asset_id": getattr(a, "asset_id", ""),
            "rights_status": getattr(a, "rights_status", ""),
            "verification_status": getattr(a, "verification_status", ""),
            "file_present": bool(getattr(a, "file_present", False)),
            "publish_candidate": bool(getattr(a, "publish_candidate", False)),
        }
        assets.append(rec)
    media_ok = all(bool(getattr(a, "file_present", False)) for a in records)
    legacy_ok = all(bool(getattr(a, "publish_candidate", False)) for a in records)
    verdicts_ok = []
    for a, rec in zip(records, assets):
        verdict = structured_publish_candidate(a, columns=license_columns)
        rec["license_ok"] = verdict.ok
        rec["license_codes"] = list(verdict.codes)
        rec["license_reasons"] = list(verdict.reasons)
        verdicts_ok.append(verdict.ok)
        expect = str(getattr(a, "sha256", "") or "")
        if not expect:
            rec["hash_recheck"] = "HASH_UNAVAILABLE"
            continue
        actual = compute_sha256(getattr(a, "local_path", ""))
        if not actual:
            rec["hash_recheck"] = "FILE_UNREADABLE"
            legacy_ok = False
        elif actual != expect:
            rec["hash_recheck"] = "HASH_MISMATCH"
            legacy_ok = False
        else:
            rec["hash_recheck"] = "HASH_OK"
    structured_ok = bool(verdicts_ok) and all(verdicts_ok)
    license_ok = legacy_ok and structured_ok
    out["assets"] = assets
    out["media_ok"] = bool(media_ok)
    out["license_ok"] = bool(license_ok)
    if not media_ok:
        out["reasons"].append("同一 key 下存在文件未在位的素材，整组不通过")
    if not license_ok:
        out["reasons"].append("同一 key 下存在未通过授权/候选判定的素材（含残留 unknown），整组不通过")
    return out


def promote_task(**kwargs: Any) -> Dict[str, Any]:
    """对单篇 QUALITY_PASSED 稿补图并决定是否晋级 READY（参数见 :func:`_promote_task_impl`）。

    D-053 第 4 项：返回结构（含异常原因）在交给调用方打印/落盘前整体脱敏。
    """
    return redact_obj(_promote_task_impl(**kwargs))


def _promote_task_impl(
    *,
    task: Any,
    queue: Any,
    media_service: Any,
    illustrator: Any,
    review_fn: Any,
    timezone: str = "Asia/Shanghai",
    topic: Optional[dict] = None,
    vision: Any = None,
    review_config: Any = None,
) -> Dict[str, Any]:
    """对单篇 QUALITY_PASSED 稿补图并决定是否晋级 READY。不改非 QUALITY_PASSED 任务状态。

    D-060 第 4 项（负责人 02:55 定序）：生成新图 → 新图单独通过证明校验与视觉审核（``vision``，未注入即
    失败关闭）→ 旧图在素材库单事务内标 superseded（素材库在事务内再按同一份新图视觉记录复核「已通过」）→
    写回稿件并进入合规链路（复审、AI 标识、素材授权、READY）。新图不过：不写稿件、不标旧图、任务保持原状态。
    """
    tid = str(getattr(task, "task_id", "") or "")
    status = str(getattr(task, "status", "") or "")
    result: Dict[str, Any] = {
        "task_id": tid,
        "ok": False,
        "status": status,
        "reason": "",
        "promoted": False,
    }
    if status != QUALITY_PASSED:
        result["reason"] = f"只处理 QUALITY_PASSED 稿，当前状态为 {status or '空'}"
        return result

    payload = dict(getattr(task, "payload", None) or {})
    content = payload.get("content") or {}
    if not content:
        result["reason"] = "任务还没有正文（payload.content 为空），保持原状态"
        return result

    from content_quality.models import draft_from_dict, compute_content_hash

    draft = draft_from_dict(content)
    sha_before = compute_content_hash(draft)

    if illustrator is None:
        result["reason"] = "未配置图像后端，不补图，保持原状态"
        return result

    # D-060 R1（负责人 03:44 / 12-04）：新图登记、稿件引用替换、旧图 supersede、复审与状态变更在**同一条
    # 连接、同一个事务**内完成；审核全部通过才提交，任何一步失败（含异常）整体回滚——审核不过时新图文件
    # 可留盘，但库里不登记。登记表与队列不能共用一个事务时拒绝开始（不出图、不写库）。
    registry = getattr(media_service, "registry", None) if media_service is not None else None
    if registry is None:
        # 没有素材登记表：新图无处登记，_new_image_precheck 必然失败关闭，任何写库之前即返回。
        return _promote_steps(result, _NullTxn(), task=task, tid=tid, payload=payload, draft=draft,
                              sha_before=sha_before, queue=queue, media_service=media_service,
                              illustrator=illustrator, review_fn=review_fn, timezone=timezone,
                              topic=topic, vision=vision, review_config=review_config)
    from .promote_txn import PromoteTransactionBroken, PromoteTransactionError, can_share, promote_transaction

    why = can_share(registry, queue)
    if why:
        result["atomic"] = {"used": False, "refused": why}
        result["reason"] = (f"无法在同一连接同一事务内完成新图登记、引用替换、supersede 与状态变更（{why}），"
                            "失败关闭：不出图、不写库，保持原状态")
        return result
    atomic: Dict[str, Any] = {"used": True, "committed": False}
    result["atomic"] = atomic
    try:
        with promote_transaction(registry, queue) as txn:
            atomic["steps"] = txn.steps          # 共享列表：中途异常时也能看出走到了哪一步
            _promote_steps(result, txn, task=task, tid=tid, payload=payload, draft=draft,
                           sha_before=sha_before, queue=queue, media_service=media_service,
                           illustrator=illustrator, review_fn=review_fn, timezone=timezone,
                           topic=topic, vision=vision, review_config=review_config)
            if result.get("ok"):
                txn.mark_commit()
    except PromoteTransactionBroken as exc:
        _txn_broken(result, str(exc))        # D-063b B4：如实报告，不声称回滚
    except PromoteTransactionError as exc:
        _rolled_back(result, f"单事务失败，整体回滚：{exc}")
    except Exception as exc:  # noqa: BLE001  提交或回滚本身出错：按失败关闭处理
        _rolled_back(result, f"单事务异常，整体回滚：{type(exc).__name__}: {exc}")
    else:
        if result.get("ok"):
            atomic["committed"] = True
        else:
            _rolled_back(result, "")
    return result


class _NullTxn:
    """没有素材登记表时的占位：不建事务（此路径在任何写库之前就失败关闭）。"""

    steps: List[str] = []

    def step(self, name: str) -> None:  # noqa: ARG002
        return None


def _txn_broken(result: Dict[str, Any], reason: str) -> None:
    """D-063b B4：外层事务被提前结束。此前写入可能已生效：不声称已回滚，也不声称已晋级，要求人工核查。"""
    atomic = result.setdefault("atomic", {"used": True})
    atomic["committed"] = False
    atomic["rolled_back"] = False
    atomic["broken"] = True
    result["ok"] = False
    result["promoted"] = False
    result["status"] = "UNKNOWN"
    result["needs_manual_check"] = True
    result["reason"] = f"单事务被提前结束，未能保证回滚（此前写入可能已生效），需人工核查：{reason}"


def _rolled_back(result: Dict[str, Any], reason: str) -> None:
    """整体回滚后的结果整理：不再声称已晋级/已标旧图；原因里写明已回滚。"""
    atomic = result.setdefault("atomic", {"used": True})
    atomic["committed"] = False
    atomic["rolled_back"] = True
    if result.get("superseded"):
        result["superseded_rolled_back"] = result.pop("superseded")
    result["ok"] = False
    result["promoted"] = False
    result["status"] = QUALITY_PASSED
    if reason:
        result["reason"] = reason
    elif result.get("reason"):
        result["reason"] = result["reason"] + "（单事务整体回滚：新图未登记、旧图未标、稿件与状态未改）"


def _promote_steps(result: Dict[str, Any], txn: Any, *, task: Any, tid: str, payload: Dict[str, Any],
                   draft: Any, sha_before: str, queue: Any, media_service: Any, illustrator: Any,
                   review_fn: Any, timezone: str, topic: Optional[dict], vision: Any,
                   review_config: Any) -> Dict[str, Any]:
    """D-060 R1：晋级各步（在调用方给出的单事务内执行；任何一步失败直接返回，由调用方整体回滚）。"""
    from content_quality.models import compute_content_hash

    txn.step("generate_register")
    try:
        outcome = illustrator.ensure_for_topic(
            media_service,
            topic or {},
            draft=draft,
            timezone=timezone,
            bind_id=tid,
            task_id=tid,
        )
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"配图过程异常，保持原状态：{type(exc).__name__}: {exc}"
        return result

    result["illustration"] = outcome.to_dict() if hasattr(outcome, "to_dict") else {"ok": bool(getattr(outcome, "ok", False))}
    if not getattr(outcome, "ok", False):
        result["reason"] = (
            f"配图未通过，保持原状态：{getattr(outcome, 'code', '')} {getattr(outcome, 'reason', '')}"
        ).strip()
        return result

    new_content = draft.to_dict()
    sha_after = compute_content_hash(draft)
    result["content_sha256_before"] = sha_before
    result["content_sha256_after"] = sha_after
    hash_changed = sha_before != sha_after
    result["hash_changed"] = hash_changed

    # D-060 第 4 项（负责人 02:55）：新图先单独过证明校验与视觉审核；不过 → 整体回滚：
    # 不写回稿件、不标旧图 superseded、任务保持原状态（失败关闭）。
    txn.step("new_image_precheck")
    new_id = str(getattr(outcome, "asset_id", "") or "")
    registry_for_swap = getattr(media_service, "registry", None)
    pre = _new_image_precheck(registry_for_swap, new_id, draft=draft, topic=topic or {},
                              vision=vision, review_config=review_config)
    result["new_image_check"] = pre["check"]
    if not pre["passed"]:
        result["reason"] = ("新图未通过证明校验或视觉审核，整体回滚（不写稿件、不标旧图），保持原状态："
                            + "；".join(pre["reasons"]))
        return result

    # D-059 第 2 项 + D-060 第 4 项：新图通过后，同键下未被当前稿件引用的旧 AI 图在素材库单事务内标
    # superseded；素材库在同一事务、写入前按新图视觉记录再核「已通过」，不满足整批回滚。失败则保持原状态。
    txn.step("supersede")
    current_payload = dict(payload)
    current_payload["content"] = new_content
    current_payload["illustration"] = result["illustration"]
    try:
        from ttauto.media.supersede import supersede_after_swap

        result["superseded"] = supersede_after_swap(
            registry_for_swap, tid, current_payload, new_id, review_record=pre["record"])
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"标记被替换旧图失败，保持原状态：{type(exc).__name__}: {exc}"
        return result

    txn.step("swap_reference")
    # 进入合规链路：写回最新正文（extra 图注、新图引用），再复审。哈希变了不得沿用旧审核记录。
    try:
        queue.update_status(
            tid, QUALITY_PASSED,
            payload={"content": new_content, "illustration": result["illustration"]},
        )
    except Exception as exc:  # noqa: BLE001
        result["reason"] = (f"写回稿件失败，保持原状态：{type(exc).__name__}: {exc}"
                            + ("（旧图已标 superseded，稿件仍引用旧图，复审/闸门按引用已替换素材失败关闭）"
                               if result.get("superseded") else ""))
        return result
    getter = getattr(queue, "get_task", None)
    if callable(getter):
        try:
            task = getter(tid) or task
        except Exception:  # noqa: BLE001
            pass

    txn.step("review")
    if review_fn is None:
        result["reason"] = "未配置复审，保持原状态（补图后必须重跑复审和闸门）"
        return result
    try:
        review_out = review_fn(task_id=tid, draft=draft, topic=topic or {}, task=task)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"复审异常，保持原状态：{type(exc).__name__}: {exc}"
        return result

    releases = bool(getattr(review_out, "releases", False))
    if hasattr(review_out, "decision"):
        releases = releases or str(getattr(review_out.decision, "decision", "")).upper() in {
            "PASS", "RELEASE", "RELEASED",
        }
    result["review_releases"] = releases
    if not releases:
        reasons = []
        rec = getattr(review_out, "record", None)
        if rec is not None:
            reasons = list(getattr(rec, "blocking_reasons", None) or [])
        if not reasons and hasattr(review_out, "decision"):
            reasons = list(getattr(review_out.decision, "reasons", None) or [])
        result["reason"] = "复审未通过，保持原状态" + (("：" + "；".join(reasons[:6])) if reasons else "")
        return result

    txn.step("ai_label")
    if not explicit_ai_label_ok(getattr(draft, "body", "") or ""):
        result["reason"] = "显式 AI 标识判定未通过，保持原状态（闸门拦截）"
        return result

    txn.step("evaluate_media")
    registry = getattr(media_service, "registry", None)
    media = evaluate_media(registry, tid, payload=current_payload)
    result["media"] = media
    if not (media.get("media_ok") and media.get("license_ok")):
        result["reason"] = "素材或授权未通过（同一 key 残留不合格图则整组不过），保持原状态" + (
            "：" + "；".join(media.get("reasons") or [])
        )
        return result

    txn.step("status_ready")
    try:
        queue.update_status(tid, READY, payload={"ready_via": "illustrate_promote"})
    except Exception as exc:  # noqa: BLE001
        result["reason"] = f"晋级 READY 失败，保持原状态：{type(exc).__name__}: {exc}"
        return result

    result["ok"] = True
    result["promoted"] = True
    result["status"] = READY
    result["reason"] = "补图、复审与素材授权均通过，已 QUALITY_PASSED→READY"
    return result


def _new_image_precheck(registry: Any, new_id: str, *, draft: Any, topic: Dict[str, Any],
                        vision: Any, review_config: Any) -> Dict[str, Any]:
    """D-060 第 4 项：新图单独核验（不写库）。先查证明/授权/哈希（复用 ``check_asset_passed``，不通过就不调视觉），
    再用视觉后端看新图；视觉结果组成一份只含新图的审核记录，交给素材库 supersede 事务内复核。"""
    from ttauto.media.supersede import _IMAGE_TYPES, check_asset_passed

    out: Dict[str, Any] = {"passed": False, "reasons": [], "check": {"asset_id": new_id}, "record": None}
    if registry is None or not new_id:
        out["reasons"].append("没有素材登记表或新图 id 为空，无法核验新图")
        return out
    try:
        rec = registry.get(new_id)
    except Exception as exc:  # noqa: BLE001
        out["reasons"].append(f"读取新图失败：{type(exc).__name__}: {exc}")
        return out
    if rec is None:
        out["reasons"].append(f"新图 {new_id[:8]} 不在素材库")
        return out
    if str(getattr(rec, "media_type", "") or "").strip().lower() not in _IMAGE_TYPES:
        out["reasons"].append(f"新图 {new_id[:8]} 不是图片")
        return out
    probe = getattr(registry, "available_license_columns", None)
    try:
        columns = probe() if callable(probe) else None
    except Exception:  # noqa: BLE001
        columns = None
    first = check_asset_passed(rec, review_record=None, license_columns=columns,
                               review_config=review_config)
    bad = ([k for k in ("superseded",) if first.get(k)]
           + [k for k in _PRE_REVIEW_KEYS if not first.get(k)])
    out["check"] = dict(first, passed=False)
    if bad:
        out["reasons"].append(f"新图 {new_id[:8]} 证明/授权/哈希未通过：{', '.join(bad)}")
        return out
    if vision is None:
        out["reasons"].append("未配置视觉后端，新图无法完成视觉审核")
        return out
    title = str(getattr(draft, "title", "") or topic.get("title") or "")
    summary = str(getattr(draft, "summary", "") or topic.get("summary") or "")
    topic_text = "；".join(x for x in (title, summary) if x)[:300]
    try:
        vdict = dict(vision.check_image(getattr(rec, "local_path", None), topic_text=topic_text).to_dict())
    except Exception as exc:  # noqa: BLE001  视觉异常 = 未核验，不是通过
        vdict = {"ok": False, "code": "VISION_EXCEPTION",
                 "reason": f"视觉后端异常，失败关闭：{type(exc).__name__}"}
    vdict["asset_id"] = new_id
    record = {"source": "illustrate_promote_new_image_precheck",
              "media_results": {"vision": {"configured": True, "all_ok": vdict.get("ok") is True,
                                           "results": [vdict]}}}
    item = check_asset_passed(rec, review_record=record, license_columns=columns,
                              review_config=review_config)
    out["check"] = dict(item, vision=redact_obj(vdict))
    if not item.get("passed"):
        out["reasons"].append(f"新图 {new_id[:8]} 视觉审核未通过：{vdict.get('code') or ''} {vdict.get('reason') or ''}".strip())
        return out
    out["passed"] = True
    out["record"] = record
    return out


# ---------------------------------------------------------------------------
# D-060 第 1 项：复用已通过素材的晋级入口（illustrate-promote --reuse-current）
# ---------------------------------------------------------------------------
#: 新增原因码（失败一律保持原状态，不写库）
REUSE_NOT_QUALITY_PASSED = "REUSE_NOT_QUALITY_PASSED"
REUSE_NO_CONTENT = "REUSE_NO_CONTENT"
REUSE_NO_REFERENCE = "REUSE_NO_REFERENCE"
REUSE_MEDIA_STORE_ERROR = "REUSE_MEDIA_STORE_ERROR"
REUSE_ASSET_NOT_PASSED = "REUSE_ASSET_NOT_PASSED"
REUSE_C3_FAILED = "REUSE_C3_FAILED"
REUSE_REVIEW_UNAVAILABLE = "REUSE_REVIEW_UNAVAILABLE"
REUSE_REVIEW_ERROR = "REUSE_REVIEW_ERROR"
REUSE_REVIEW_NOT_PASS = "REUSE_REVIEW_NOT_PASS"
REUSE_CONTENT_CHANGED = "REUSE_CONTENT_CHANGED"
REUSE_VISION_NOT_OK = "REUSE_VISION_NOT_OK"
REUSE_AI_LABEL_FAILED = "REUSE_AI_LABEL_FAILED"
REUSE_BODY_TOO_SHORT = "REUSE_BODY_TOO_SHORT"
REUSE_MEDIA_NOT_OK = "REUSE_MEDIA_NOT_OK"
REUSE_WRITE_FAILED = "REUSE_WRITE_FAILED"
REUSE_PROMOTED = "REUSE_PROMOTED"
REUSE_CODES = (
    REUSE_NOT_QUALITY_PASSED, REUSE_NO_CONTENT, REUSE_NO_REFERENCE, REUSE_MEDIA_STORE_ERROR,
    REUSE_ASSET_NOT_PASSED, REUSE_C3_FAILED, REUSE_REVIEW_UNAVAILABLE, REUSE_REVIEW_ERROR,
    REUSE_REVIEW_NOT_PASS, REUSE_CONTENT_CHANGED, REUSE_VISION_NOT_OK, REUSE_AI_LABEL_FAILED,
    REUSE_BODY_TOO_SHORT, REUSE_MEDIA_NOT_OK, REUSE_WRITE_FAILED, REUSE_PROMOTED,
)
_PRE_REVIEW_KEYS = ("publish_candidate", "structured_license_ok", "license_checker_ok", "hash_ok")


def promote_reuse_current(**kwargs: Any) -> Dict[str, Any]:
    """D-060 第 1 项：不出图，按稿件当前引用的素材晋级（参数见 :func:`_promote_reuse_impl`）。返回整体脱敏。"""
    return redact_obj(_promote_reuse_impl(**kwargs))


def _promote_reuse_impl(
    *,
    task: Any,
    queue: Any,
    media_service: Any,
    review_fn: Any,
    topic: Optional[dict] = None,
    review_config: Any = None,
    validate_fn: Any = None,
    today: Any = None,
) -> Dict[str, Any]:
    """只替换正常晋级里的「出图」一步：不调用 illustrator、不改正文、不写 payload.content。

    顺序（任一不满足即保持原状态、不写库，并给出 ``reason_code``）：
    1. 只接受 QUALITY_PASSED；须有正文。
    2. 稿件当前引用的每张素材（D-059 口径）存在、未被替换、可发布候选、结构化授权与
       license_checker 放行、文件哈希一致（视觉在第 5 步以本轮复审记录核对）。
    3. C3：``ttauto.validator.validate_generated_content``（与流水线同一调用，素材类可延后项除外）。
    4. 完整复审（与正常晋级同一个 ``review_fn``，其中含 C2 fact_checker 与视觉），判定须为 PASS 且放行；
       复审所审内容哈希须等于库中正文哈希（不得因自动修改而晋级另一份内容）。
    5. 本轮复审记录里每张引用素材 VISION_OK 且 file_sha256 与登记一致。
    6. 显式 AI 标识、正文字数下限、``evaluate_media``（传入当前 payload，与闸门同一取键）。
    7. 写 READY（只追加 ``ready_via`` 与复用记录，正文不变）。
    """
    from content_quality.models import compute_content_hash, draft_from_dict
    from ttauto.media.supersede import plan_task, referenced_asset_ids, referenced_vision_ok

    tid = str(getattr(task, "task_id", "") or "")
    status = str(getattr(task, "status", "") or "")
    result: Dict[str, Any] = {"task_id": tid, "ok": False, "status": status, "promoted": False,
                              "mode": "reuse_current", "image_generation_calls": 0,
                              "reason_code": "", "reason": ""}

    def fail(code: str, reason: str) -> Dict[str, Any]:
        result["reason_code"] = code
        result["reason"] = reason + "，保持原状态"
        return result

    if status != QUALITY_PASSED:
        return fail(REUSE_NOT_QUALITY_PASSED, f"只处理 QUALITY_PASSED 稿，当前状态为 {status or '空'}")
    payload = dict(getattr(task, "payload", None) or {})
    content = payload.get("content") or {}
    if not isinstance(content, dict) or not content:
        return fail(REUSE_NO_CONTENT, "任务还没有正文（payload.content 为空）")
    draft = draft_from_dict(content)
    sha = compute_content_hash(draft)
    result["content_sha256"] = sha
    refs = referenced_asset_ids(payload)
    result["referenced"] = refs
    if not refs:
        return fail(REUSE_NO_REFERENCE, "稿件没有引用任何素材，无从复用")

    registry = getattr(media_service, "registry", None)
    key = media_key_of(task)
    try:
        records = list(registry.list_by_trend(str(key)))
        probe = getattr(registry, "available_license_columns", None)
        columns = probe() if callable(probe) else None
    except Exception as exc:  # noqa: BLE001
        return fail(REUSE_MEDIA_STORE_ERROR, f"读取素材失败：{type(exc).__name__}: {exc}")
    pre = plan_task(records, payload, review_record=None, license_columns=columns,
                    review_config=review_config, today=today)
    bad = []
    for item in pre.get("referenced_checks") or []:
        aid = str(item.get("asset_id") or "")[:8]
        if not item.get("exists"):
            bad.append(f"{aid}:not_found")
            continue
        if item.get("superseded"):
            bad.append(f"{aid}:superseded")
        bad.extend(f"{aid}:{k}" for k in _PRE_REVIEW_KEYS if not item.get(k))
    result["asset_checks"] = pre.get("referenced_checks")
    if bad:
        return fail(REUSE_ASSET_NOT_PASSED, "引用素材未达「已通过」：" + ", ".join(bad))

    if validate_fn is not None:
        try:
            c3_errors = list(validate_fn(task=task, draft=draft, topic=topic or {}))
        except Exception as exc:  # noqa: BLE001
            c3_errors = [f"C3 异常：{type(exc).__name__}: {exc}"]
        result["c3_errors"] = c3_errors
        if c3_errors:
            return fail(REUSE_C3_FAILED, "C3 校验未通过：" + "；".join(c3_errors[:6]))
    else:
        return fail(REUSE_C3_FAILED, "未提供 C3 校验，失败关闭")

    if review_fn is None:
        return fail(REUSE_REVIEW_UNAVAILABLE, "未配置复审")
    try:
        review_out = review_fn(task_id=tid, draft=draft, topic=topic or {}, task=task)
    except Exception as exc:  # noqa: BLE001
        return fail(REUSE_REVIEW_ERROR, f"复审异常：{type(exc).__name__}: {exc}")
    dec = str(getattr(getattr(review_out, "decision", None), "decision", "") or "").upper()
    releases = bool(getattr(review_out, "releases", False))
    result["review_decision"] = dec
    if dec != "PASS" or not releases:
        rec = getattr(review_out, "record", None)
        reasons = list(getattr(rec, "blocking_reasons", None) or []) if rec is not None else []
        return fail(REUSE_REVIEW_NOT_PASS, f"复审结果 {dec or '空'}，不是 PASS"
                    + (("：" + "；".join(reasons[:6])) if reasons else ""))
    reviewed_sha = str(getattr(review_out, "sha256", "") or "")
    reviewed_draft = getattr(review_out, "draft", None)
    if reviewed_draft is not None:
        reviewed_sha = compute_content_hash(reviewed_draft)
    result["reviewed_sha256"] = reviewed_sha
    if reviewed_sha != sha:
        return fail(REUSE_CONTENT_CHANGED, "复审所审内容与库中正文哈希不一致")

    rec = getattr(review_out, "record", None)
    media_results = getattr(rec, "media_results", None) if rec is not None else None
    by_id = {str(getattr(r, "asset_id", "") or ""): r for r in records}
    no_vision = [aid[:8] for aid in refs
                 if not referenced_vision_ok({"media_results": media_results}, by_id.get(aid))]
    if no_vision:
        return fail(REUSE_VISION_NOT_OK, "本轮复审没有这些素材的 VISION_OK：" + ", ".join(no_vision))

    body = str(getattr(draft, "body", "") or "")
    if not explicit_ai_label_ok(body):
        return fail(REUSE_AI_LABEL_FAILED, "显式 AI 标识判定未通过")
    from ttauto.writer.speculation_revise import _min_body_len
    min_len = _min_body_len(str(content.get("content_type") or getattr(task, "content_type", "")
                                or "article"))
    result["body_chars"] = len(body)
    if len(body) < min_len:
        return fail(REUSE_BODY_TOO_SHORT, f"正文 {len(body)} 字，低于下限 {min_len} 字")

    media = evaluate_media(registry, key, payload=payload)
    result["media"] = media
    if not (media.get("media_ok") and media.get("license_ok")):
        return fail(REUSE_MEDIA_NOT_OK, "素材或授权未通过：" + "；".join(media.get("reasons") or []))

    # 写库前重读：状态仍为 QUALITY_PASSED、正文哈希与引用未变，否则不晋级（失败关闭）
    try:
        fresh = queue.get_task(tid)
    except Exception as exc:  # noqa: BLE001
        return fail(REUSE_WRITE_FAILED, f"写库前重读任务失败：{type(exc).__name__}: {exc}")
    fresh_payload = dict(getattr(fresh, "payload", None) or {}) if fresh is not None else {}
    fresh_content = fresh_payload.get("content") or {}
    if (fresh is None or str(getattr(fresh, "status", "") or "") != QUALITY_PASSED
            or not isinstance(fresh_content, dict) or not fresh_content
            or compute_content_hash(draft_from_dict(fresh_content)) != sha
            or referenced_asset_ids(fresh_payload) != refs):
        return fail(REUSE_CONTENT_CHANGED, "写库前重读：任务状态、正文或素材引用已变化")

    try:
        queue.update_status(tid, READY, payload={
            "ready_via": "illustrate_promote_reuse",
            "reuse_current": {"asset_ids": refs, "content_sha256": sha},
        })
    except Exception as exc:  # noqa: BLE001
        return fail(REUSE_WRITE_FAILED, f"晋级 READY 失败：{type(exc).__name__}: {exc}")
    result.update(ok=True, promoted=True, status=READY, reason_code=REUSE_PROMOTED,
                  reason="复用当前已通过素材：C3、复审 PASS、视觉、AI 标识、字数与素材授权均通过，"
                         "已 QUALITY_PASSED→READY（未出图）")
    return result


__all__ = ["evaluate_media", "media_key_of", "promote_task", "promote_reuse_current",
           "REUSE_CODES"]
