"""D-059 第 2 项：被替换的旧 AI 配图标为 superseded；复审、闸门、晋级只看未被替换的素材，
并逐张核对稿件当前引用的素材。

存储（不改表结构）：沿用既有列——``verification_status = 'SUPERSEDED'``（不在 VERIFIED/DEFERRED 内，
``publish_candidate`` 天然为 False，发布路径不会把它当候选）、``verification_notes = 'superseded_by=<新图 asset_id>'``、
``failure_reason`` 写原因、``payload_json["superseded"] = {"by", "at", "reason"}``。旧库没有这种行，行为与改前一致。

口径（取严）：
* **稿件当前引用的素材**：``payload.content.extra.ai_illustration_asset_id``、``payload.illustration.asset_id``、
  ``payload.asset_ids``、``payload.media.asset_ids`` 的并集。
* **旧 AI 图**：同一素材键（trend_id，空则 task_id）下、未被当前稿件引用、``media_type`` 为图片、
  ``source_platform == 'ai_illustration'`` 且 ``source_url`` 以 ``ai-illustration://`` 开头、尚未 superseded 的素材。
  非 AI 图、被引用的图一律不标。
* 复审/闸门/晋级：跳过 superseded；当前引用的每一张须存在于同一素材键下且不是 superseded（视觉与版权照常由
  media_checker / license_checker / 结构化台账逐张判定）。引用了 superseded 或找不到的素材、或同键下有
  superseded 素材而稿件没有任何引用 → 失败关闭。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SUPERSEDED = "SUPERSEDED"
AI_PLATFORM = "ai_illustration"
AI_URL_PREFIX = "ai-illustration://"
REFERENCE_PROBLEM_CODE = "MEDIA_REFERENCE_INVALID"
_IMAGE_TYPES = ("image", "photo", "picture", "img")


def is_superseded(record: Any) -> bool:
    return str(getattr(record, "verification_status", "") or "").strip().upper() == SUPERSEDED


def is_ai_illustration(record: Any) -> bool:
    return (str(getattr(record, "source_platform", "") or "") == AI_PLATFORM
            and str(getattr(record, "source_url", "") or "").startswith(AI_URL_PREFIX)
            and str(getattr(record, "media_type", "") or "").lower() in _IMAGE_TYPES)


def referenced_asset_ids(payload: Any) -> List[str]:
    """稿件当前引用的素材 id（保持出现顺序、去重）。"""
    p = payload if isinstance(payload, dict) else {}
    out: List[str] = []

    def add(x: Any) -> None:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)

    content = p.get("content") if isinstance(p.get("content"), dict) else {}
    extra = content.get("extra") if isinstance(content.get("extra"), dict) else {}
    add(extra.get("ai_illustration_asset_id"))
    illu = p.get("illustration")
    if isinstance(illu, dict):
        add(illu.get("asset_id"))
    for ids in (p.get("asset_ids"), (p.get("media") or {}).get("asset_ids")
                if isinstance(p.get("media"), dict) else None):
        if isinstance(ids, (list, tuple)):
            for x in ids:
                add(x)
    return out


def select_assets(records: Iterable[Any], payload: Any) -> Tuple[List[Any], List[str]]:
    """返回（参与复审/闸门的素材 = 未被替换的素材，引用问题清单）。问题清单非空即须失败关闭。"""
    records = list(records or [])
    by_id = {str(getattr(r, "asset_id", "") or ""): r for r in records}
    active = [r for r in records if not is_superseded(r)]
    refs = referenced_asset_ids(payload)
    problems: List[str] = []
    for aid in refs:
        rec = by_id.get(aid)
        if rec is None:
            problems.append(f"稿件引用的素材 {aid[:8]} 在本稿素材键下不存在")
        elif is_superseded(rec):
            problems.append(f"稿件引用的素材 {aid[:8]} 已被替换（superseded），不得使用")
    if not refs and len(active) != len(records):
        problems.append("本稿素材键下有已被替换（superseded）的素材，但稿件没有引用任何素材，无法确认当前用图")
    return active, problems


def supersede_candidates(records: Iterable[Any], payload: Any) -> List[Any]:
    """同一素材键下、未被当前稿件引用、尚未 superseded 的旧 AI 图。"""
    refs = set(referenced_asset_ids(payload))
    return [r for r in records or []
            if is_ai_illustration(r) and not is_superseded(r)
            and str(getattr(r, "asset_id", "") or "") not in refs]


def referenced_vision_ok(review_record: Optional[Dict[str, Any]], asset: Any) -> bool:
    """当前内容哈希对应的审核记录里，该素材有视觉通过结果且文件哈希一致。"""
    if not isinstance(review_record, dict):
        return False
    media = review_record.get("media_results")
    vision = media.get("vision") if isinstance(media, dict) else None
    results = vision.get("results") if isinstance(vision, dict) else None
    aid = str(getattr(asset, "asset_id", "") or "")
    sha = str(getattr(asset, "sha256", "") or "")
    for r in results or []:
        if (isinstance(r, dict) and str(r.get("asset_id") or "") == aid and r.get("ok") is True
                and str(r.get("code") or "") == "VISION_OK" and sha
                and str(r.get("file_sha256") or "") == sha):
            return True
    return False


def supersede_after_swap(registry: Any, key: str, payload: Any, new_asset_id: str, *,
                         reason: str = "换图成功：被新 AI 配图替换",
                         review_record: Optional[Dict[str, Any]] = None) -> List[str]:
    """换图成功后把同键下未被引用的旧 AI 图标为 superseded（registry 单事务）。

    只在新图存在于同键下、不是 superseded、是可发布候选、且被当前稿件引用时才标；否则不标（返回 []），
    旧图继续参与复审/闸门（失败关闭方向）。registry 不支持该操作（旧实现/测试替身）时同样不标。
    D-060 第 4 项：``review_record``（新图在稿件当前内容哈希下的审核记录）交给素材库在写入事务内复核
    「已通过」；不给或不通过时素材库整批回滚并抛错（调用方失败关闭）。
    """
    fn = getattr(registry, "supersede_assets", None)
    new_id = str(new_asset_id or "").strip()
    if registry is None or not callable(fn) or not key or not new_id:
        return []
    if new_id not in referenced_asset_ids(payload):
        return []
    records = list(registry.list_by_trend(str(key)))
    new = next((r for r in records if str(getattr(r, "asset_id", "") or "") == new_id), None)
    if new is None or is_superseded(new) or not bool(getattr(new, "publish_candidate", False)):
        return []
    olds = [str(getattr(r, "asset_id", "")) for r in supersede_candidates(records, payload)]
    if not olds:
        return []
    return list(fn(olds, by=new_id, reason=reason, by_review_record=review_record) or [])


#: D-059「已通过」逐项检查键（视觉在最后）；plan_task 与 registry.supersede_assets（D-060 第 4 项）共用
PASSED_CHECK_KEYS = ("publish_candidate", "structured_license_ok", "license_checker_ok", "hash_ok", "vision_ok")


def check_asset_passed(rec: Any, *, review_record: Optional[Dict[str, Any]],
                       license_columns: Any = None, review_config: Any = None,
                       today: Any = None) -> Dict[str, Any]:
    """单张素材的 D-059「已通过」判定（唯一实现）：不是 superseded、可发布候选、结构化授权通过、
    license_checker 放行、文件哈希与登记一致、给定审核记录里视觉 VISION_OK 且文件哈希一致。
    返回逐项结果；``item["passed"]`` 为总判定。"""
    from content_quality.license_binding import compute_sha256
    from content_quality.license_policy import structured_publish_candidate

    item: Dict[str, Any] = {"asset_id": str(getattr(rec, "asset_id", "") or ""), "exists": rec is not None}
    if rec is None:
        item["passed"] = False
        return item
    item["superseded"] = is_superseded(rec)
    item["publish_candidate"] = bool(getattr(rec, "publish_candidate", False))
    try:
        item["structured_license_ok"] = bool(
            structured_publish_candidate(rec, columns=license_columns).ok)
    except Exception as exc:  # noqa: BLE001
        item["structured_license_ok"] = False
        item["structured_license_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from content_quality.license_checker import audit_asset
        from content_quality.config import ReviewConfig
        kw = {"today": today} if today is not None else {}
        item["license_checker_ok"] = bool(
            audit_asset(rec, review_config or ReviewConfig(), **kw).releases)
    except Exception as exc:  # noqa: BLE001
        item["license_checker_ok"] = False
        item["license_checker_error"] = f"{type(exc).__name__}: {exc}"
    expect = str(getattr(rec, "sha256", "") or "")
    item["hash_ok"] = bool(expect) and compute_sha256(getattr(rec, "local_path", "")) == expect
    item["vision_ok"] = referenced_vision_ok(review_record, rec)
    item["passed"] = (not item["superseded"]) and all(item.get(k) for k in PASSED_CHECK_KEYS)
    return item


def plan_task(records: Sequence[Any], payload: Any, *, review_record: Optional[Dict[str, Any]],
              license_columns: Any = None, review_config: Any = None,
              today: Any = None) -> Dict[str, Any]:
    """CLI ``media-supersede`` 的判定（只读）。

    「已通过」= 稿件当前引用的**每一张**素材：存在于同一素材键下、不是 superseded、是可发布候选、
    结构化授权通过、license_checker 判定放行、文件哈希与登记一致、当前内容哈希对应的审核记录里
    视觉结果为 VISION_OK 且文件哈希一致。任一不满足 → eligible=False，不标任何图。
    """
    records = list(records or [])
    by_id = {str(getattr(r, "asset_id", "") or ""): r for r in records}
    refs = referenced_asset_ids(payload)
    reasons: List[str] = []
    checks: List[Dict[str, Any]] = []
    if not refs:
        reasons.append("稿件没有引用任何素材")
    for aid in refs:
        rec = by_id.get(aid)
        if rec is None:
            checks.append({"asset_id": aid, "exists": False})
            reasons.append(f"引用的素材 {aid[:8]} 不在本稿素材键下")
            continue
        item = check_asset_passed(rec, review_record=review_record, license_columns=license_columns,
                                  review_config=review_config, today=today)
        item.pop("passed", None)    # plan_task 的输出字段与 D-059 保持一致
        checks.append(item)
        for k in PASSED_CHECK_KEYS:
            if not item.get(k):
                reasons.append(f"引用的素材 {aid[:8]} 未通过：{k}")
        if item["superseded"]:
            reasons.append(f"引用的素材 {aid[:8]} 已被替换（superseded）")
    eligible = not reasons
    cands = supersede_candidates(records, payload) if eligible else []
    return {
        "referenced": refs,
        "referenced_checks": checks,
        "eligible": eligible,
        "reasons": reasons,
        "by": refs[0] if refs else "",
        "candidates": [str(getattr(r, "asset_id", "")) for r in cands],
        "already_superseded": [str(getattr(r, "asset_id", "")) for r in records if is_superseded(r)],
        "skipped_non_ai": [str(getattr(r, "asset_id", "")) for r in records
                           if not is_ai_illustration(r) and not is_superseded(r)
                           and str(getattr(r, "asset_id", "")) not in refs],
    }


__all__ = [
    "SUPERSEDED", "REFERENCE_PROBLEM_CODE", "is_superseded", "is_ai_illustration",
    "referenced_asset_ids", "select_assets", "supersede_candidates", "referenced_vision_ok",
    "supersede_after_swap", "plan_task", "check_asset_passed", "PASSED_CHECK_KEYS",
]
