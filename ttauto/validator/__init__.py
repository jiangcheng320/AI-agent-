"""内容 / 素材 / 授权 校验。

发布前的硬闸门：任何一项不通过都不得进入发布流程。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..media import MediaAsset

# 质量阈值（可按需外置到配置）
MIN_TITLE_LENGTH = 4
MAX_TITLE_LENGTH = 60
MIN_BODY_LENGTH = 10
PLACEHOLDER_MARKERS = ("模板占位", "placeholder", "待 AI 生成")


@dataclass
class ValidationIssue:
    code: str
    message: str
    severity: str = "error"  # error | warning

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, "severity": self.severity}


@dataclass
class ValidationResult:
    issues: List[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, code: str, message: str, severity: str = "error") -> None:
        self.issues.append(ValidationIssue(code, message, severity))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": [i.to_dict() for i in self.errors],
            "warnings": [i.to_dict() for i in self.warnings],
        }


# ------------------------------------------------------------------ 单项检查
def check_text_quality(title: str, body: str) -> ValidationResult:
    res = ValidationResult()
    t = (title or "").strip()
    b = (body or "").strip()
    if not t:
        res.add("TITLE_EMPTY", "标题为空")
    elif len(t) < MIN_TITLE_LENGTH:
        res.add("TITLE_TOO_SHORT", f"标题过短（< {MIN_TITLE_LENGTH} 字）：{t!r}")
    elif len(t) > MAX_TITLE_LENGTH:
        res.add("TITLE_TOO_LONG", f"标题过长（> {MAX_TITLE_LENGTH} 字）", "warning")
    if not b:
        res.add("BODY_EMPTY", "正文为空")
    elif len(b) < MIN_BODY_LENGTH:
        res.add("BODY_TOO_SHORT", f"正文过短（< {MIN_BODY_LENGTH} 字）")
    lowered = (t + b).lower()
    for marker in PLACEHOLDER_MARKERS:
        if marker.lower() in lowered:
            res.add("PLACEHOLDER_CONTENT", f"内容仍是占位文本（命中 {marker!r}），不允许发布")
            break
    return res


def check_media_authorization(assets: List[MediaAsset] | List[Dict[str, Any]]) -> ValidationResult:
    """素材授权检查：授权不明一律拦截。"""
    res = ValidationResult()
    if not assets:
        return res
    for i, asset in enumerate(assets):
        if isinstance(asset, MediaAsset):
            allowed = asset.publish_allowed
            license_status = asset.license_status
            src = asset.source_url
        else:
            allowed = bool(asset.get("publish_allowed"))
            license_status = asset.get("license_status", "unknown")
            src = asset.get("source_url", "")
        if not allowed:
            res.add(
                "MEDIA_LICENSE_UNKNOWN",
                f"第 {i + 1} 份素材授权状态为 {license_status!r}，禁止自动发布：{src}",
            )
    return res


def check_duplicate(queue: Any, dedup_key: str, *, exclude_task_id: Optional[str] = None) -> ValidationResult:
    """任务去重检查。"""
    res = ValidationResult()
    existing = queue.get_by_dedup_key(dedup_key) if queue is not None else None
    if existing is not None and existing.task_id != exclude_task_id:
        res.add(
            "DUPLICATE_TASK",
            f"已存在相同 dedup_key 的任务：{existing.task_id}（状态 {existing.status}）",
        )
    return res


def validate_publish_ready(
    queue: Any,
    task: Any,
    *,
    media_assets: Optional[List[Any]] = None,
    allow_placeholder: bool = False,
) -> ValidationResult:
    """发布前总校验。"""
    res = ValidationResult()
    payload = getattr(task, "payload", {}) or {}
    content = payload.get("content") or {}

    title = content.get("title") or getattr(task, "title", "") or ""
    body = content.get("body") or ""
    text_res = check_text_quality(title, body)
    if allow_placeholder:
        text_res.issues = [i for i in text_res.issues if i.code != "PLACEHOLDER_CONTENT"]
    res.issues.extend(text_res.issues)

    res.issues.extend(check_media_authorization(media_assets or []).issues)

    if queue is not None:
        res.issues.extend(
            check_duplicate(queue, task.dedup_key, exclude_task_id=task.task_id).issues
        )

    if not getattr(task, "dedup_key", None):
        res.add("DEDUP_KEY_MISSING", "任务缺少 dedup_key")
    return res


# ======================================================================
# 阶段 3：AI 生成内容的事实核验、禁编造、重复检测、素材就绪度
# ======================================================================

import hashlib  # noqa: E402
import re  # noqa: E402

#: 需要核验的具体事实模式
#: D-046：量词/单位表与比分规则与 C2（content_quality.fact_checker）**共用同一份**，
#: 不再各自维护（缺口 8：「11 家」「64 个」「22 人」两层都核验）。
from content_quality.fact_checker import (  # noqa: E402
    CLAIM_UNIT_RE as _UNIT_RE,
    SCORE_RE as _SCORE_RE,
    allowed_numbers as _fc_allowed_numbers,
    allowed_unit_pairs as _fc_allowed_unit_pairs,
    allowed_score_pairs as _fc_allowed_score_pairs,
    specific_claim_evidenced as _fc_claim_evidenced,
    build_evidence_text as _fc_build_evidence_text,
)
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*%")
# D-049：三位以上整数不得从小数里拆出来（「3.512」不得抽出「512」）。
_BIG_NUM_RE = re.compile(r"(?<![.\d])\d{3,}(?![.\d])")
# D-049：完整小数（如「3.5」）作为整体抽出，不得再按 \d+ 拆成 3 和 5。
_DECIMAL_RE = re.compile(r"(?<![.\d])\d+\.\d+(?![.\d])")
_DIGIT_RUN_RE = re.compile(r"\d+")  # 仅保留；白名单与核验不再使用

#: 把数字归一化后再比对，避免 1,234 与 1234 被判为不同
_SEPARATORS = str.maketrans("", "", ",， 　")


def extract_specific_claims(text: str) -> List[str]:
    """抽出文本中"可被核验也可能被编造"的具体数字型断言。"""
    if not text:
        return []
    found: List[str] = []
    for pattern in (_SCORE_RE, _PERCENT_RE, _UNIT_RE, _DECIMAL_RE, _BIG_NUM_RE):
        found.extend(m.group(0).strip() for m in pattern.finditer(text))
    # 去重且保持顺序
    seen, out = set(), []
    for item in found:
        key = item.translate(_SEPARATORS)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def build_allowed_digit_set(topic: Dict[str, Any]) -> set:
    """从已知事实中收集允许出现的数字。

    ## V4.2-B1.2 / C3：与 C1（提示词）、C2（事实核验）保持**同一口径**

    正文里的数字**只有**在
    :func:`content_quality.source_registry.body_usable_as_evidence`
    判定通过时才纳入白名单——与 ``fact_checker`` 用的是**同一个函数**，
    不是"两边各写一遍差不多"的规则。

    这是 B1.1 审计 F-08 的直接修复：旧实现里"已知事实"被四处重复定义
    （提示词 / 事实核验 / 生成后校验 / 来源核验），口径一旦分叉，
    只改一处就会让生成必然失败或让校验凭空变宽。
    """
    # D-045 / D-046：证据范围与 C2 ``build_evidence_text`` 完全相同（已批准标题、
    # 可用正文、可用 merged 正文；采集元数据与平台指标不产生数字）。
    # D-049：按完整数字串（含小数）收集，与 C2 ``allowed_numbers`` 是同一个函数，
    # 不得把「3.5」拆成 3 和 5。依赖异常 → 空集（失败关闭，不放宽）。
    try:
        return _fc_allowed_numbers(_fc_build_evidence_text(topic))
    except Exception:                       # pragma: no cover
        return set()


def check_fact_verifiability(
    draft: Any,
    topic: Dict[str, Any],
    *,
    forbid_unverified_specifics: bool = True,
) -> ValidationResult:
    """事实可核验性检查。

    1. 来源链接缺失或非 http(s) → 来源不可核验（error）。
    2. 正文出现「已知事实里没有的数字型具体断言」→ 疑似编造（error/warning）。
    3. 出现采访 / 独家 / 亲历等表述 → 禁止（error）。
    4. facts 条目缺少 evidence 或标为 UNVERIFIED → 不得作为确定事实（error）。
    """
    res = ValidationResult()

    source_url = str(topic.get("source_url") or "").strip()
    if not source_url:
        res.add("SOURCE_MISSING", "热点缺少来源链接，无法核验事实")
    elif not source_url.lower().startswith(("http://", "https://")):
        res.add("SOURCE_UNVERIFIABLE", f"来源链接格式不可核验：{source_url!r}")

    if not topic.get("title"):
        res.add("TOPIC_TITLE_MISSING", "热点缺少标题，无法核验选题")

    text = draft.text_for_review() if hasattr(draft, "text_for_review") else str(draft)

    # D-045：与原文发布日期语义一致的日期表达（正文可作证据时）先抹掉再抽断言，
    # 与 fact_checker 同口径；其余数字照常核验。
    try:
        from content_quality import fact_checker as _fc
        text, _publish_hits = _fc.mask_publish_dates(text, _fc.publish_date_of(topic))
        whitelist = _fc_build_evidence_text(topic)
        allowed = _fc_allowed_numbers(whitelist)
        unit_pairs = _fc_allowed_unit_pairs(whitelist)
        score_pairs = _fc_allowed_score_pairs(whitelist)
    except Exception:                       # pragma: no cover - 依赖异常 → 不放宽
        allowed, unit_pairs, score_pairs = set(), set(), set()

    unverified: List[str] = []
    for claim in extract_specific_claims(text):
        # D-049：按完整断言核验（小数不拆、单位绑定、比分成对），与 C2 同一组谓词。
        if _fc_claim_evidenced(
            claim, allowed=allowed, unit_pairs=unit_pairs, score_pairs=score_pairs,
        ):
            continue
        unverified.append(claim)

    if unverified:
        severity = "error" if forbid_unverified_specifics else "warning"
        shown = "、".join(unverified[:8])
        res.add(
            "UNVERIFIED_SPECIFIC_CLAIM",
            f"文案出现已知事实中不存在的具体数字断言（疑似编造）：{shown}"
            + ("" if len(unverified) <= 8 else f" 等 {len(unverified)} 处"),
            severity,
        )

    from ..writer.service import find_fabrication_markers

    markers = find_fabrication_markers(text)
    if markers:
        res.add(
            "FORBIDDEN_FABRICATION",
            f"出现禁止的采访/独家/亲历类表述：{'、'.join(markers)}",
        )

    facts = getattr(draft, "facts", None) or []
    if facts:
        bad = []
        for i, f in enumerate(facts):
            if not isinstance(f, dict):
                bad.append(f"#{i + 1}")
                continue
            evidence = str(f.get("evidence") or "").strip()
            if not evidence or evidence.upper().startswith("UNVERIFIED") or evidence in ("无", "N/A", "n/a"):
                bad.append(f"#{i + 1}:{str(f.get('claim') or '')[:20]}")
        if bad:
            res.add(
                "FACT_WITHOUT_EVIDENCE",
                f"{len(bad)} 条事实缺少可核验依据，不得作为确定事实发布：{'；'.join(bad[:5])}",
            )
    return res


def content_fingerprint(content_type: str, text: str) -> str:
    """内容指纹：按体裁 + 归一化正文生成，用于检测重复文案。"""
    normalized = re.sub(r"\s+", "", text or "").lower()
    payload = f"{content_type}::{normalized}".encode("utf-8")
    return "c:" + hashlib.sha1(payload).hexdigest()[:40]


def similarity_ratio(a: str, b: str) -> float:
    """简单字符级相似度（0~1），用于近似重复检测。"""
    from difflib import SequenceMatcher

    na = re.sub(r"\s+", "", a or "")
    nb = re.sub(r"\s+", "", b or "")
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def check_content_duplicate(
    queue: Any,
    *,
    content_type: str,
    fingerprint: str,
    text: str,
    exclude_task_id: Optional[str] = None,
    similarity_threshold: float = 0.9,
) -> ValidationResult:
    """同一热点（或任意历史任务）生成重复文案时检出。"""
    res = ValidationResult()
    if queue is None:
        return res
    try:
        tasks = queue.list_tasks(limit=500)
    except Exception:  # pragma: no cover - 队列不可用时不应阻塞
        return res

    for task in tasks:
        if task.task_id == exclude_task_id:
            continue
        payload = getattr(task, "payload", None) or {}
        existing_fp = payload.get("content_fingerprint")
        existing_type = (payload.get("content") or {}).get("content_type")
        if existing_fp and existing_fp == fingerprint and existing_type == content_type:
            res.add(
                "DUPLICATE_CONTENT",
                f"与任务 {task.task_id} 的 {content_type} 文案指纹完全相同",
            )
            return res
        existing_text = (payload.get("content") or {}).get("body")
        if existing_text and existing_type == content_type:
            ratio = similarity_ratio(text, existing_text)
            if ratio >= similarity_threshold:
                res.add(
                    "DUPLICATE_CONTENT",
                    f"与任务 {task.task_id} 的 {content_type} 文案相似度 {ratio:.2f}，判定为重复",
                )
                return res
    return res


def check_generation_metadata(generation: Dict[str, Any]) -> ValidationResult:
    """模型调用元数据完整性检查（需求：记录模型、时间、热点 ID、状态、错误）。"""
    res = ValidationResult()
    if not generation:
        res.add("GENERATION_MISSING", "缺少模型调用记录")
        return res
    if not generation.get("ok"):
        res.add(
            "GENERATION_NOT_OK",
            f"模型调用未成功：{generation.get('error_type')} {generation.get('error')}",
        )
    for key, code in (("model", "GENERATION_MODEL_MISSING"),
                      ("generated_at", "GENERATION_TIME_MISSING"),
                      ("prompt_version", "GENERATION_PROMPT_VERSION_MISSING")):
        if not generation.get(key):
            res.add(code, f"模型调用记录缺少 {key}")
    if not generation.get("is_ai"):
        res.add("GENERATION_NOT_AI",
                "内容并非由 AI 模型生成（如模板占位），不得计入 AI 生成成功")
    return res


def check_media_readiness(
    readiness: Any,
    content_type: str,
    *,
    requires_media: bool,
) -> ValidationResult:
    """素材就绪度检查。"""
    res = ValidationResult()
    if not requires_media:
        return res
    if readiness is None:
        res.add("MEDIA_REQUIRED_MISSING", f"{content_type} 需要素材，但未提供素材信息")
        return res
    if not getattr(readiness, "has_candidate", False):
        blocked = getattr(readiness, "blocked", []) or []
        detail = "；".join(
            f"{getattr(b, 'asset_id', '')[:8]}={getattr(b, 'rights_status', '')}"
            for b in blocked[:3]
        )
        res.add(
            "MEDIA_NOT_READY",
            f"{content_type} 需要已获授权的素材，但当前没有任何可用素材"
            + (f"（被拦截：{detail}）" if detail else ""),
        )
    return res


def validate_generated_content(
    draft: Any,
    topic: Dict[str, Any],
    generation: Dict[str, Any],
    *,
    queue: Any = None,
    task_id: Optional[str] = None,
    readiness: Any = None,
    requires_media: bool = False,
    forbid_unverified_specifics: bool = True,
    similarity_threshold: float = 0.9,
) -> ValidationResult:
    """生成后、入候选前的总检查。"""
    res = ValidationResult()
    text = draft.text_for_review() if hasattr(draft, "text_for_review") else ""
    body = getattr(draft, "body", "") or ""

    res.issues.extend(check_generation_metadata(generation).issues)
    res.issues.extend(check_text_quality(getattr(draft, "title", "") or "", body).issues)
    res.issues.extend(
        check_fact_verifiability(
            draft, topic, forbid_unverified_specifics=forbid_unverified_specifics
        ).issues
    )

    if body:
        fp = content_fingerprint(getattr(draft, "content_type", ""), text)
        res.issues.extend(
            check_content_duplicate(
                queue, content_type=getattr(draft, "content_type", ""),
                fingerprint=fp, text=text, exclude_task_id=task_id,
                similarity_threshold=similarity_threshold,
            ).issues
        )

    res.issues.extend(
        check_media_readiness(readiness, getattr(draft, "content_type", ""),
                              requires_media=requires_media).issues
    )
    return res


__all__ = [
    "ValidationIssue", "ValidationResult",
    "check_text_quality", "check_media_authorization", "check_duplicate",
    "validate_publish_ready",
    # 阶段 3
    "extract_specific_claims", "build_allowed_digit_set", "check_fact_verifiability",
    "content_fingerprint", "similarity_ratio", "check_content_duplicate",
    "check_generation_metadata", "check_media_readiness", "validate_generated_content",
]
