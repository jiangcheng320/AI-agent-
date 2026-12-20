"""算法备案边界：维持自用、暂不备案。

用户拍板（项目负责人转达）：
- 系统不得对外提供生成式 AI 服务，不得做推荐分发。
- 「不对外提供、不做推荐」是不可突破的边界，不得做出对外服务入口。
- 发布须做可核验的 AI 显式标识，并使用平台「引用 AI」。

本模块只做边界判定与发布前核验，不开放任何对外接口，不改生产配置。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

# 失败关闭码
ALG_EXTERNAL_SERVICE_FORBIDDEN = "ALG_EXTERNAL_SERVICE_FORBIDDEN"
ALG_RECOMMENDATION_FORBIDDEN = "ALG_RECOMMENDATION_FORBIDDEN"
ALG_AI_LABEL_MISSING = "ALG_AI_LABEL_MISSING"
ALG_AI_LABEL_UNVERIFIABLE = "ALG_AI_LABEL_UNVERIFIABLE"
ALG_AI_LABEL_NEGATED = "ALG_AI_LABEL_NEGATED"
ALG_PLATFORM_CITE_AI_MISSING = "ALG_PLATFORM_CITE_AI_MISSING"

# 与 policy_checker._AI_LABEL_PATTERNS 对齐的可核验显式标识（小写匹配）
_EXPLICIT_AI_LABELS = (
    "本文由ai生成", "本文由 ai 生成", "ai生成", "人工智能生成", "由ai撰写",
    "ai辅助生成", "ai创作", "生成式人工智能生成", "ai合成", "本内容由ai",
    "配图由ai生成", "引用ai", "引用 ai",
)

# 硬边界：不允许被配置关闭。
EXTERNAL_GENERATION_ALLOWED = False
RECOMMENDATION_DISTRIBUTION_ALLOWED = False


@dataclass
class BoundaryVerdict:
    ok: bool
    codes: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def fail(self, code: str, reason: str) -> None:
        self.ok = False
        self.codes.append(code)
        self.reasons.append(f"{code}: {reason}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "codes": list(self.codes),
            "reasons": list(self.reasons),
            "details": dict(self.details),
        }


def refuse_external_generation(*, intent: str = "") -> BoundaryVerdict:
    """任何「对外提供生成式 AI 服务」的意图一律拒绝。不可配置放开。"""
    v = BoundaryVerdict(ok=False)
    v.fail(
        ALG_EXTERNAL_SERVICE_FORBIDDEN,
        "本系统维持自用、暂不算法备案，不得对外提供生成式 AI 服务"
        + (f"（意图：{intent}）" if intent else ""),
    )
    v.details["external_generation_allowed"] = EXTERNAL_GENERATION_ALLOWED
    return v


def refuse_recommendation(*, intent: str = "") -> BoundaryVerdict:
    """任何推荐分发意图一律拒绝。不可配置放开。"""
    v = BoundaryVerdict(ok=False)
    v.fail(
        ALG_RECOMMENDATION_FORBIDDEN,
        "本系统不做推荐分发（算法备案边界，不可突破）"
        + (f"（意图：{intent}）" if intent else ""),
    )
    v.details["recommendation_distribution_allowed"] = RECOMMENDATION_DISTRIBUTION_ALLOWED
    return v


def _gather_text(draft_or_content: Any) -> str:
    if draft_or_content is None:
        return ""
    if isinstance(draft_or_content, str):
        return draft_or_content
    if isinstance(draft_or_content, dict):
        parts = [
            str(draft_or_content.get(k) or "")
            for k in ("title", "body", "summary", "opening", "text", "video_caption")
        ]
        extra = draft_or_content.get("extra") or {}
        if isinstance(extra, dict):
            parts.append(str(extra.get("ai_label") or ""))
            parts.append(str(extra.get("ai_credit") or ""))
        return "\n".join(parts)
    # ContentDraft-like
    if hasattr(draft_or_content, "text_for_review"):
        try:
            return str(draft_or_content.text_for_review() or "")
        except Exception:
            pass
    parts = [str(getattr(draft_or_content, k, "") or "")
             for k in ("title", "body", "summary", "opening", "video_caption")]
    return "\n".join(parts)


def explicit_ai_label_in_text(text: str) -> str:
    """宽松子串表（大小写不敏感）。D-051 第 1b 项起**不再用于**审核记录与放行闸门的标识核验，
    只供成稿后处理判断「是否已含标识」等非判定用途；判定一律用 :func:`canonical_ai_label_in_body`。"""
    low = (text or "").lower()
    return next((p for p in _EXPLICIT_AI_LABELS if p in low), "")


#: D-051 第 1b 项：唯一认可的 AI 显式标识原文（全角句号、大写 AI），与
#: ``ttauto.writer.service.EXPLICIT_AI_LABEL`` 相同。
CANONICAL_AI_LABEL = "本文由AI生成。"


def canonical_ai_label_in_body(body: Any) -> str:
    """D-051 第 1b 项：只判断正文末段是否逐字等于「本文由AI生成。」。

    只看**正文**（不含标题、摘要、extra）：去掉末尾空行后，正文最后一段（最后一个非空行，
    去掉首尾空白）必须**逐字**等于「本文由AI生成。」——单独成段、位于正文末段。
    其他写法一律不算：半角句号、小写 ai、全角 ＡＩ、加空格、「人工智能生成」、否定句、
    提及语境、引语/代码块里、只在标题里、在正文开头或中间。命中返回该原文，否则返回空串。

    本函数**不**检查剩余正文里的否定表述，供 ``apply_explicit_ai_label`` 判断是否还需追加末段。
    审核记录与闸门的放行判定一律用 :func:`explicit_ai_label_ok`。
    """
    if not isinstance(body, str) or not body:
        return ""
    lines = [ln for ln in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
             if ln.strip()]
    if not lines:
        return ""
    return CANONICAL_AI_LABEL if lines[-1].strip() == CANONICAL_AI_LABEL else ""


#: D-051 第 1c 项（负责人 15:21）：去掉标准末段后，剩余正文若仍含下列否定表述则一律拒绝。
#: 大小写不敏感子串匹配；拿不准一律当否定（失败关闭），不做复杂语义放行。
#: 不得用本表去自动删句。
AI_LABEL_NEGATION_PHRASES = (
    "本文并非AI生成",
    "本文不是AI生成",
    "并非由AI生成",
    "不是由AI生成",
    "非AI生成",
    "不是AI生成",
)


def strip_canonical_ai_label_last_paragraph(body: Any) -> str:
    """从正文去掉作为末段的「本文由AI生成。」，不改其他内容、不删其他句子。

    只在最后一个非空行去掉首尾空白后逐字等于标准末段时去掉该行；末行含零宽空格、
    行首 BOM 等偏严情况不去掉（也不因此放宽判定）。返回值仅供判定，不得写回稿件。
    """
    if not isinstance(body, str) or not body:
        return body or ""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    i = len(lines) - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    if i < 0:
        return ""
    if lines[i].strip() == CANONICAL_AI_LABEL:
        return "\n".join(lines[:i])
    return text


#: D-052 第 1 项（负责人 16:41 下达，授权 16:45）：1c 重做，只收紧。
#: 去掉标准末段后，剩余正文先做三步归一化（NFKC → 去掉全部空白与零宽/格式字符 → 小写），
#: 再按下列三类匹配，任一命中即记录与闸门都拒。拿不准一律当否定（中性句误拦可接受）。
#: 第 1 类：「ai」「人工智能」「机器生成」前 8 个字以内出现否定词。
AI_LABEL_NEGATION_WORDS = ("不", "非", "未", "无", "没", "绝非", "并非", "并不", "不是")
#: D-053 第 7 项（负责人 18:06 裁定）：新增 aigc，按第 1 类口径（归一化后前 8 字内有否定词即拦，
#: 不做英文单词边界判断）；不带否定的 AIGC 照常放行；「本文不讨论AIGC产业」误拦已接受。
AI_LABEL_NEGATION_TARGETS = ("ai", "人工智能", "机器生成", "aigc")
AI_LABEL_NEGATION_WINDOW = 8
#: 第 2 类：声称人工/真人创作的说法（归一化后匹配）。
AI_LABEL_HUMAN_AUTHORED_PHRASES = ("纯人工", "人工撰写", "人工创作", "真人撰写", "全人工")
#: 第 3 类：英文 not / non / no 加 ai（归一化已去空白，允许中间夹最多 3 个非字母数字符号，如连字符）。
AI_LABEL_NEGATION_EN_RE = re.compile(r"(?:not|non|no)[^0-9a-z\u4e00-\u9fff]{0,3}ai")


def normalize_for_negation(text: Any) -> str:
    """D-052 第 1 项：NFKC → 去掉全部空白及零宽/格式字符（Unicode Cf 类，含 ZWSP、BOM、ZWJ 等）→ 小写。

    只供否定判定使用，不得写回稿件。"""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = "".join(ch for ch in s
                if not ch.isspace() and unicodedata.category(ch) != "Cf")
    return s.lower()


def _normalize_with_gaps(text: Any) -> "tuple[str, list]":
    """与 :func:`normalize_for_negation` 同一归一化，另返回 ``gaps[k]``：归一化后第 k 个字符之前
    是否删掉过空白/零宽/格式字符（用于判断英文单词边界；末尾另多一位）。"""
    s = unicodedata.normalize("NFKC", str(text or ""))
    out: list = []
    gaps: list = []
    pending = False
    for ch in s:
        if ch.isspace() or unicodedata.category(ch) == "Cf":
            pending = True
            continue
        low = ch.lower()
        for k, c in enumerate(low):
            out.append(c)
            gaps.append(pending if k == 0 else False)
        pending = False
    gaps.append(pending)
    return "".join(out), gaps


def _is_latin_letter(ch: str) -> bool:
    return "a" <= ch <= "z"


def ai_token_at(norm: str, gaps: list, p: int) -> bool:
    """D-053 第 2 项：归一化文本 ``norm[p:p+2] == "ai"`` 是否是独立的英文单词「ai」。

    左右两侧紧邻的若是拉丁字母且中间没有被删掉的空白/零宽字符，就视为别的单词的一部分
    （Dubai、Mainz、Taipei、Shanghai、Bahrain 等），不再作为目标词。"""
    if norm[p:p + 2] != "ai":
        return False
    left_ok = p == 0 or gaps[p] or not _is_latin_letter(norm[p - 1])
    q = p + 2
    right_ok = q >= len(norm) or gaps[q] or not _is_latin_letter(norm[q])
    return left_ok and right_ok


#: D-054 第 2 项（授权 18:35）：英文目标词按整词匹配（左右紧邻不是拉丁字母，或中间删掉过空白/零宽）。
#: ``a.i`` 可带末尾的点（A.I.、A.I、A. I.、全角Ａ．Ｉ．经 NFKC 后同形）。
AI_EN_TOKENS = ("openai", "aigc", "ais", "a.i", "ai")
_EN_NEG_BEFORE_RE = re.compile(r"(?:not|non|no)[^0-9a-z\u4e00-\u9fff]{0,3}$")
#: D-055 第 2 项（授权 19:20）：英文否定词补左词边界（左侧紧邻不是拉丁字母，或中间删掉过空白/零宽），
#: 修掉 casino / Bruno / piano AI 这类单词结尾恰为 no/non/not 的误拦。cannot 整词仍算否定（不因
#: 左词边界变成放行）。
EN_NEGATION_WORDS = ("cannot", "not", "non", "no")
_EN_NEG_SEP_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]{0,3}")


def en_negation_before(norm: str, gaps: list, start: int) -> str:
    """``norm[:start]`` 是否以「整词英文否定词 + 至多 3 个非字母数字符号」结尾；命中返回该片段，否则空串。"""
    for k in range(0, 4):
        sep_end = start
        sep_start = start - k
        if sep_start < 0:
            break
        sep = norm[sep_start:sep_end]
        if k and not _EN_NEG_SEP_RE.fullmatch(sep):
            break
        for word in EN_NEGATION_WORDS:
            p = sep_start - len(word)
            if p >= 0 and norm[p:sep_start] == word:
                if p == 0 or gaps[p] or not _is_latin_letter(norm[p - 1]):
                    return norm[p:start]
    return ""


def ai_tokens(norm: str, gaps: list) -> "list[tuple[int, int, str]]":
    """归一化文本里所有整词英文目标词 ``(start, end, token)``（同一起点取最长者）。"""
    found: dict = {}
    for tok in AI_EN_TOKENS:
        p = norm.find(tok)
        while p >= 0:
            e = p + len(tok)
            if tok == "a.i" and e < len(norm) and norm[e] == ".":
                e += 1
            left_ok = p == 0 or gaps[p] or not _is_latin_letter(norm[p - 1])
            right_ok = e >= len(norm) or gaps[e] or not _is_latin_letter(norm[e])
            if left_ok and right_ok and p not in found:
                found[p] = (p, e, tok)
            p = norm.find(tok, p + 1)
    return [found[k] for k in sorted(found)]


def ai_label_negation_hit(text: Any) -> str:
    """剩余正文中命中的否定表述；未命中返回空串。

    先按 D-051 第 1c 项原短语表做大小写不敏感子串匹配（命中返回原短语，行为不变）；
    再按 D-052 第 1 项三类规则在归一化文本上匹配（命中返回「类别:命中片段」）。
    """
    raw = str(text or "")
    if not raw:
        return ""
    hay = raw.lower()
    for phrase in AI_LABEL_NEGATION_PHRASES:
        if phrase.lower() in hay:
            return phrase
    norm, gaps = _normalize_with_gaps(raw)
    if not norm:
        return ""
    # 第 1 类：目标词前 8 个字以内出现否定词（D-053 第 2 项：英文 ai 只在单词边界上生效）
    for target in AI_LABEL_NEGATION_TARGETS:
        start = norm.find(target)
        while start >= 0:
            if target == "ai" and not ai_token_at(norm, gaps, start):
                start = norm.find(target, start + 1)
                continue
            window = norm[max(0, start - AI_LABEL_NEGATION_WINDOW):start]
            for word in AI_LABEL_NEGATION_WORDS:
                if word in window:
                    return f"neg_before_target:{window[window.rfind(word):]}{target}"
            start = norm.find(target, start + 1)
    # D-054 第 2 项：整词英文目标词（ai、ais、a.i.、aigc、openai）同样适用第 1 类窗口规则
    tokens = ai_tokens(norm, gaps)
    for start, end, tok in tokens:
        window = norm[max(0, start - AI_LABEL_NEGATION_WINDOW):start]
        for word in AI_LABEL_NEGATION_WORDS:
            if word in window:
                return f"neg_before_target:{window[window.rfind(word):]}{norm[start:end]}"
    # 第 2 类：人工/真人创作说法
    for phrase in AI_LABEL_HUMAN_AUTHORED_PHRASES:
        if phrase in norm:
            return f"human_authored:{phrase}"
    # 第 3 类：英文否定 + ai（D-055 第 2 项：否定词须是整词，见 ``en_negation_before``）
    p = norm.find("ai")
    while p >= 0:
        if ai_token_at(norm, gaps, p):
            neg = en_negation_before(norm, gaps, p)
            if neg:
                return f"en_negation:{neg}ai"
        p = norm.find("ai", p + 1)
    # D-054 第 2 项：not/non/no 之后紧跟任一整词英文目标词（D-055 第 2 项：同样要求整词否定词）
    for start, end, tok in tokens:
        neg = en_negation_before(norm, gaps, start)
        if neg:
            return f"en_negation:{neg}{norm[start:end]}"
    return ""


def explicit_ai_label_ok(body: Any) -> str:
    """D-051 第 1c 项：审核记录 ``explicit_ok`` / ``in_text`` 与闸门 ``explicit_ai_label`` 的共用判定。

    先要求末段为标准原文，再从正文去掉该标准末段；若剩余正文仍含否定 AI 生成的表述，返回空串（拒绝）。
    不得删改正文。命中且无否定时返回标准原文。
    """
    raw = body if isinstance(body, str) else _body_of(body)
    if not canonical_ai_label_in_body(raw):
        return ""
    remainder = strip_canonical_ai_label_last_paragraph(raw)
    if ai_label_negation_hit(remainder):
        return ""
    return CANONICAL_AI_LABEL


def _body_of(content: Any) -> str:
    """只取正文：字符串按正文处理；dict 取 ``body``；对象取 ``.body``。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("body") or "")
    return str(getattr(content, "body", "") or "")


def _platform_cite_ai(source: Any) -> bool:
    """平台「引用 AI」是否已从可信记录中核验为已勾选。

    不采信调用方 payload 自报；只认审核记录 / 发布台账上由系统写入的标记。
    """
    if source is None:
        return False
    if isinstance(source, dict):
        for key in ("platform_cite_ai", "platform_cite_ai_applied", "cite_ai"):
            if source.get(key) is True:
                return True
        # 嵌套审核记录
        for nest in ("compliance_results", "review", "publish_flags"):
            inner = source.get(nest)
            if isinstance(inner, dict) and _platform_cite_ai(inner):
                return True
        return False
    for key in ("platform_cite_ai", "platform_cite_ai_applied", "cite_ai"):
        if getattr(source, key, None) is True:
            return True
    return False


def check_publish_ai_marking(
    content: Any,
    *,
    trusted_record: Any = None,
    require_platform_cite: bool = True,
) -> BoundaryVerdict:
    """真实发布前：可核验的显式 AI 标识 + 平台「引用 AI」。失败关闭。

    ``ai_label_applied`` 自报布尔值不足以为证；必须在正文中找到固定标识表述。
    平台「引用 AI」必须出现在可信记录里，不得只靠调用方 payload 声明。
    """
    v = BoundaryVerdict(ok=True)
    text = _gather_text(content)
    # D-051 第 1c 项：与审核记录 explicit_ok / in_text 共用 explicit_ai_label_ok
    # （先认标准末段，再去掉该末段后检查否定表述）。
    body = _body_of(content)
    canonical_hit = canonical_ai_label_in_body(body)
    negation = ai_label_negation_hit(strip_canonical_ai_label_last_paragraph(body))
    hit = explicit_ai_label_ok(body)
    v.details["explicit_label_hit"] = hit
    v.details["canonical_last_paragraph"] = canonical_hit
    v.details["negation_hit"] = negation
    v.details["text_len"] = len(text)
    if not canonical_hit:
        v.fail(
            ALG_AI_LABEL_MISSING,
            "正文末段找不到单独成段的固定 AI 显式标识「本文由AI生成。」，失败关闭",
        )
    elif negation:
        v.fail(
            ALG_AI_LABEL_NEGATED,
            f"去掉标准末段后，剩余正文仍含否定 AI 生成的表述「{negation}」，失败关闭（不得删句放行）",
        )
    cite = _platform_cite_ai(trusted_record)
    v.details["platform_cite_ai"] = cite
    if require_platform_cite and not cite:
        v.fail(
            ALG_PLATFORM_CITE_AI_MISSING,
            "可信记录中未核验到平台「引用 AI」已勾选，失败关闭（不采信调用方自报）",
        )
    return v


def gate_checks_for_publish(
    task: Any = None,
    *,
    content: Any = None,
    trusted_record: Any = None,
    require_platform_cite: bool = True,
) -> List[Dict[str, Any]]:
    """给放行闸门用的额外检查项。"""
    if content is None and task is not None:
        payload = getattr(task, "payload", None) or {}
        if isinstance(payload, dict):
            content = payload.get("content")
        if trusted_record is None and isinstance(payload, dict):
            # 仅当记录来自审核落库（非调用方随请求附带）时，由闸门调用方传入 trusted_record
            trusted_record = payload.get("review")
    marking = check_publish_ai_marking(
        content, trusted_record=trusted_record,
        require_platform_cite=require_platform_cite,
    )
    checks = [
        {
            "name": "explicit_ai_label",
            "ok": ALG_AI_LABEL_MISSING not in marking.codes
            and ALG_AI_LABEL_UNVERIFIABLE not in marking.codes
            and ALG_AI_LABEL_NEGATED not in marking.codes,
            "detail": "已在正文核验到 AI 显式标识" if marking.details.get("explicit_label_hit")
            else "正文缺少可核验的 AI 显式标识",
            "code": ALG_AI_LABEL_MISSING if ALG_AI_LABEL_MISSING in marking.codes else "",
        },
        {
            "name": "platform_cite_ai",
            "ok": ALG_PLATFORM_CITE_AI_MISSING not in marking.codes,
            "detail": "可信记录已核验平台「引用 AI」" if marking.details.get("platform_cite_ai")
            else "未核验到平台「引用 AI」",
            "code": ALG_PLATFORM_CITE_AI_MISSING if ALG_PLATFORM_CITE_AI_MISSING in marking.codes else "",
        },
        {
            "name": "no_external_generation_service",
            "ok": EXTERNAL_GENERATION_ALLOWED is False,
            "detail": "边界有效：不得对外提供生成式 AI 服务",
            "code": "" if EXTERNAL_GENERATION_ALLOWED is False else ALG_EXTERNAL_SERVICE_FORBIDDEN,
        },
        {
            "name": "no_recommendation_distribution",
            "ok": RECOMMENDATION_DISTRIBUTION_ALLOWED is False,
            "detail": "边界有效：不做推荐分发",
            "code": "" if RECOMMENDATION_DISTRIBUTION_ALLOWED is False else ALG_RECOMMENDATION_FORBIDDEN,
        },
    ]
    if EXTERNAL_GENERATION_ALLOWED:
        checks[2]["ok"] = False
        checks[2]["detail"] = "边界被破坏：对外生成服务被允许"
    if RECOMMENDATION_DISTRIBUTION_ALLOWED:
        checks[3]["ok"] = False
        checks[3]["detail"] = "边界被破坏：推荐分发被允许"
    return checks


def assert_boundary_intact() -> BoundaryVerdict:
    """模块级自检：两条硬边界必须保持关闭。"""
    v = BoundaryVerdict(ok=True)
    v.details["external_generation_allowed"] = EXTERNAL_GENERATION_ALLOWED
    v.details["recommendation_distribution_allowed"] = RECOMMENDATION_DISTRIBUTION_ALLOWED
    if EXTERNAL_GENERATION_ALLOWED:
        v.fail(ALG_EXTERNAL_SERVICE_FORBIDDEN, "对外生成服务边界被破坏")
    if RECOMMENDATION_DISTRIBUTION_ALLOWED:
        v.fail(ALG_RECOMMENDATION_FORBIDDEN, "推荐分发边界被破坏")
    return v


__all__ = [
    "ALG_AI_LABEL_MISSING",
    "ALG_AI_LABEL_NEGATED",
    "ALG_AI_LABEL_UNVERIFIABLE",
    "ALG_EXTERNAL_SERVICE_FORBIDDEN",
    "ALG_PLATFORM_CITE_AI_MISSING",
    "ALG_RECOMMENDATION_FORBIDDEN",
    "BoundaryVerdict",
    "EXTERNAL_GENERATION_ALLOWED",
    "RECOMMENDATION_DISTRIBUTION_ALLOWED",
    "assert_boundary_intact",
    "check_publish_ai_marking",
    "explicit_ai_label_in_text",
    "AI_LABEL_NEGATION_PHRASES",
    "AI_LABEL_NEGATION_WORDS",
    "AI_LABEL_NEGATION_TARGETS",
    "AI_LABEL_NEGATION_WINDOW",
    "AI_LABEL_HUMAN_AUTHORED_PHRASES",
    "AI_LABEL_NEGATION_EN_RE",
    "AI_EN_TOKENS",
    "ai_tokens",
    "normalize_for_negation",
    "CANONICAL_AI_LABEL",
    "ai_label_negation_hit",
    "canonical_ai_label_in_body",
    "explicit_ai_label_ok",
    "strip_canonical_ai_label_last_paragraph",
    "gate_checks_for_publish",
    "refuse_external_generation",
    "refuse_recommendation",
]
