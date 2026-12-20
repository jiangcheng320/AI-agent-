"""V3.2 内容审核中心的公共数据结构。

三条不可妥协的设计约束（都来自真实缺陷，不是理论洁癖）：

1. **不允许只返回 bool。** 每个否决都必须落到一条 ``Finding``：哪条规则、
   哪段文本、什么证据、怎么改。只给结论不给依据的审核等于没有审核。
2. **异常必须是 ERROR，不是 PASS。** 模型超时 / JSON 解析失败 / 规则集加载失败 /
   证据库不可用，一律 fail closed（§15）。任何 ``except`` 分支都不许返回"通过"。
3. **审核结论必须可定位到内容版本。** ``content_sha256`` + ``version`` 是审核记录与
   内容之间的唯一绑定；内容变了而审核记录没变，旧结论立即失效（§12）。

本模块只放**数据结构与纯函数**，不放业务规则。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

# --------------------------------------------------------------------- 严重级
#: 命中即否决：不得进入 READY，除非人工逐条放行
SEVERITY_BLOCKING = "blocking"
#: 重要缺陷：必须修改后复审
SEVERITY_MAJOR = "major"
#: 轻微：可自动修正或建议修改，不单独否决
SEVERITY_MINOR = "minor"
#: 仅记录，不参与判定
SEVERITY_INFO = "info"

SEVERITIES = (SEVERITY_BLOCKING, SEVERITY_MAJOR, SEVERITY_MINOR, SEVERITY_INFO)
SEVERITY_WEIGHT = {
    SEVERITY_BLOCKING: 100,
    SEVERITY_MAJOR: 10,
    SEVERITY_MINOR: 1,
    SEVERITY_INFO: 0,
}

# --------------------------------------------------------------------- 检查状态
CHECK_PASS = "PASS"
CHECK_FAIL = "FAIL"
CHECK_NEEDS_REVIEW = "NEEDS_REVIEW"
CHECK_NOT_APPLICABLE = "NOT_APPLICABLE"
#: 检查器自身出错。**语义上等同 FAIL**，绝不等同 PASS。
CHECK_ERROR = "ERROR"

CHECK_STATUSES = (CHECK_PASS, CHECK_FAIL, CHECK_NEEDS_REVIEW,
                  CHECK_NOT_APPLICABLE, CHECK_ERROR)

# --------------------------------------------------------------------- 最终判定
DECISION_PASS = "PASS"
DECISION_REVISE = "REVISE"
DECISION_REJECT = "REJECT"
DECISION_NEEDS_HUMAN = "NEEDS_HUMAN"
DECISION_BLOCKED = "BLOCKED"
#: V4.0 全自动合规：不确定 / 高风险 / 无法核验 / 无法安全自动修复，
#: 一律自动淘汰，不再转人工。语义 = "无法证明合格，按不合格处理"。
DECISION_FAIL_CLOSED = "FAIL_CLOSED"

DECISIONS = (DECISION_PASS, DECISION_REVISE, DECISION_REJECT,
             DECISION_NEEDS_HUMAN, DECISION_BLOCKED, DECISION_FAIL_CLOSED)

# --------------------------------------------------------------------- 事实状态
FACT_VERIFIED = "VERIFIED"
FACT_PARTIALLY_VERIFIED = "PARTIALLY_VERIFIED"
FACT_UNVERIFIED = "UNVERIFIED"
#: §五：找不到可靠来源支持该主张。与 UNVERIFIED 的区别是语义化的——
#: UNVERIFIED = "没核验/核验不上"，UNSUPPORTED = "**已检索但没有支持证据**"。
FACT_UNSUPPORTED = "UNSUPPORTED"
FACT_CONTRADICTED = "CONTRADICTED"
FACT_OUTDATED = "OUTDATED"
FACT_NOT_APPLICABLE = "NOT_APPLICABLE"

FACT_STATUSES = (FACT_VERIFIED, FACT_PARTIALLY_VERIFIED, FACT_UNVERIFIED,
                 FACT_UNSUPPORTED, FACT_CONTRADICTED, FACT_OUTDATED,
                 FACT_NOT_APPLICABLE)

# --------------------------------------------------------------------- 声明类型
CLAIM_NUMBER = "number"
CLAIM_DATE = "date"
CLAIM_QUOTE = "quote"
CLAIM_ATTRIBUTION = "attribution"   # "XX 表示/宣布"
CLAIM_PERSON = "person"
CLAIM_EVENT = "event"
CLAIM_GENERIC = "generic"


@dataclass
class Finding:
    """一条审核发现。**这是整个审核体系的最小证据单元。**"""

    code: str
    message: str
    severity: str = SEVERITY_MAJOR
    #: 定位：``title`` / ``body#3``（第 3 段）/ ``subtitles#2`` / ``claim#1`` / ``asset:<id>``
    location: str = ""
    #: 原文摘录（必须截取自真实内容，不得改写）
    evidence: str = ""
    rule_id: str = ""
    rule_version: str = ""
    #: 是否可以由 revision_engine 自动修（§12 只允许无风险修改）
    auto_fixable: bool = False
    suggestion: str = ""
    #: 判定依据（引用规则原文 / 外部证据 / 计算过程）
    basis: str = ""
    checker: str = ""
    #: 该条是否**单独**足以否决放行。blocking 级默认 True，其余默认 False。
    blocks_release: bool = False

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"未知严重级：{self.severity!r}")
        if self.severity == SEVERITY_BLOCKING and not self.blocks_release:
            self.blocks_release = True

    @property
    def weight(self) -> int:
        return SEVERITY_WEIGHT.get(self.severity, 1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "location": self.location,
            "evidence": self.evidence,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "auto_fixable": self.auto_fixable,
            "suggestion": self.suggestion,
            "basis": self.basis,
            "checker": self.checker,
            "blocks_release": self.blocks_release,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Finding":
        known = {k: v for k, v in data.items()
                 if k in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**known)


@dataclass
class CheckResult:
    """一个检查器的输出。"""

    checker: str
    status: str = CHECK_PASS
    findings: List[Finding] = field(default_factory=list)
    #: 结构化中间结果（写进审核报告，便于人工复核"为什么这么判"）
    data: Dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""
    #: 检查器自身错误信息（status==ERROR 时必填）
    error: str = ""

    def __post_init__(self) -> None:
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"未知检查状态：{self.status!r}")
        for f in self.findings:
            if not f.checker:
                f.checker = self.checker

    # ---- 构造快捷方式 ----
    @classmethod
    def ok(cls, checker: str, *, data: Optional[Dict[str, Any]] = None,
           checked_at: str = "") -> "CheckResult":
        return cls(checker=checker, status=CHECK_PASS,
                   data=dict(data or {}), checked_at=checked_at)

    @classmethod
    def na(cls, checker: str, reason: str) -> "CheckResult":
        return cls(checker=checker, status=CHECK_NOT_APPLICABLE,
                   data={"reason": reason})

    @classmethod
    def fail(cls, checker: str, findings: Sequence[Finding], *,
             data: Optional[Dict[str, Any]] = None,
             checked_at: str = "") -> "CheckResult":
        return cls(checker=checker, status=CHECK_FAIL,
                   findings=list(findings), data=dict(data or {}),
                   checked_at=checked_at)

    @classmethod
    def needs_review(cls, checker: str, findings: Sequence[Finding], *,
                     data: Optional[Dict[str, Any]] = None,
                     checked_at: str = "") -> "CheckResult":
        return cls(checker=checker, status=CHECK_NEEDS_REVIEW,
                   findings=list(findings), data=dict(data or {}),
                   checked_at=checked_at)

    @classmethod
    def errored(cls, checker: str, error: str) -> "CheckResult":
        """检查器崩了。**按 FAIL 处理**，并显式标注原因（§15）。

        注意：方法名不能叫 ``error`` —— 那会覆盖同名字段的默认值，
        让每条 ``CheckResult`` 的 ``error`` 都变成一个绑定方法（真发生过）。
        """
        return cls(
            checker=checker, status=CHECK_ERROR, error=error,
            findings=[Finding(
                code="CHECKER_ERROR", message=f"{checker} 检查器异常：{error}",
                severity=SEVERITY_BLOCKING, checker=checker,
                basis="检查器异常必须 fail closed：无法证明合格即视为不合格",
            )],
        )

    # ---- 查询 ----
    @property
    def blocking_findings(self) -> List[Finding]:
        return [f for f in self.findings if f.blocks_release]

    @property
    def passed(self) -> bool:
        """是否可视为"本检查通过"。ERROR 与 NEEDS_REVIEW 都不算通过。"""
        return self.status == CHECK_PASS or (
            self.status == CHECK_NOT_APPLICABLE and not self.blocking_findings
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checker": self.checker,
            "status": self.status,
            "checked_at": self.checked_at,
            "error": self.error,
            "findings": [f.to_dict() for f in self.findings],
            "data": self.data,
        }


# --------------------------------------------------------------------- 事实核验
@dataclass
class ClaimResult:
    """§4 要求的最小事实核验单元。字段名与指令一致，便于逐项核对。"""

    claim_id: str
    claim_text: str
    claim_type: str = CLAIM_GENERIC
    source_urls: List[str] = field(default_factory=list)
    source_published_at: str = ""
    checked_at: str = ""
    verification_status: str = FACT_UNVERIFIED
    confidence: float = 0.0
    evidence_excerpt: str = ""
    contradiction: str = ""
    reason: str = ""
    location: str = ""
    #: §五 语义反转检测结果（六类：夺冠/获奖/时态/确定性/方向/过去当前）
    semantic_reversal: Dict[str, Any] = field(default_factory=dict)
    #: 交给模型判断的置信度只能作为参考，不能替代外部证据（§4）
    confidence_is_model_self_report: bool = True

    # ---- V4.2-B1.2 正文接入：这条断言的依据**落在哪类材料、哪一句** ----
    #:
    #: ``evidence_source`` 取值：``meta``（采集器元数据）/ ``news_body``（原文正文）/
    #: ``official_notice``（官方通报，保留给后续链路）。空串表示"没有定位到依据"。
    #: 只回答"在哪找到的"，**不回答"这句话是否为真"**。
    evidence_source: str = ""
    #: 依据所在句（正文命中时是**那一句**，不是整段）
    evidence_excerpt_sha256: str = ""
    #: 该句所属素材的原始链接（正文 = ``news.original_url``）
    evidence_url: str = ""
    #: 该素材的**原文发布时间**（不是采集时间；缺失即空串）
    evidence_published_at: str = ""

    def __post_init__(self) -> None:
        if self.verification_status not in FACT_STATUSES:
            raise ValueError(f"未知事实状态：{self.verification_status!r}")
        self.confidence = max(0.0, min(1.0, float(self.confidence)))

    @property
    def is_safe(self) -> bool:
        """只有 VERIFIED / NOT_APPLICABLE 可直接放行。"""
        return self.verification_status in (FACT_VERIFIED, FACT_NOT_APPLICABLE)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "claim_text": self.claim_text,
            "claim_type": self.claim_type,
            "source_urls": list(self.source_urls),
            "source_published_at": self.source_published_at,
            "checked_at": self.checked_at,
            "verification_status": self.verification_status,
            "confidence": round(self.confidence, 3),
            "evidence_excerpt": self.evidence_excerpt,
            "contradiction": self.contradiction,
            "reason": self.reason,
            "location": self.location,
            "semantic_reversal": dict(self.semantic_reversal),
            "confidence_is_model_self_report": self.confidence_is_model_self_report,
            "evidence_source": self.evidence_source,
            "evidence_excerpt_sha256": self.evidence_excerpt_sha256,
            "evidence_url": self.evidence_url,
            "evidence_published_at": self.evidence_published_at,
        }


# --------------------------------------------------------------------- 评分
@dataclass
class ScoreItem:
    """§10 的分项得分。每项必须带理由，否则不允许计分。"""

    key: str
    label: str
    weight: int
    score: float
    basis: str = ""
    evidence: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.weight = int(self.weight)
        self.score = max(0.0, min(float(self.weight), float(self.score)))

    @property
    def ratio(self) -> float:
        return (self.score / self.weight) if self.weight else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "weight": self.weight,
            "score": round(self.score, 2),
            "ratio": round(self.ratio, 4),
            "basis": self.basis,
            "evidence": list(self.evidence),
        }


@dataclass
class QualityScore:
    items: List[ScoreItem] = field(default_factory=list)
    #: 被硬闸门强制置零的原因（评分不得抵消硬闸门失败，§10）
    vetoed_by: List[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        # 硬闸门失败时总分必须归零：否则报告里会出现"92 分但被拒"的怪象，
        # 读者会以为是阈值问题而不是内容问题（§10：分数不得抵消硬闸门失败）。
        if self.vetoed_by:
            return 0.0
        return round(sum(i.score for i in self.items), 2)

    @property
    def max_total(self) -> int:
        return sum(i.weight for i in self.items)

    @property
    def band(self) -> str:
        """§10 的分数带。"""
        t = self.total
        if t >= 90:
            return "PASS_CANDIDATE"
        if t >= 80:
            return "REVISE_ONCE"
        if t >= 70:
            return "REWRITE"
        return "REJECT"

    def get(self, key: str) -> Optional[ScoreItem]:
        for i in self.items:
            if i.key == key:
                return i
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "max_total": self.max_total,
            "band": self.band,
            "vetoed_by": list(self.vetoed_by),
            "items": [i.to_dict() for i in self.items],
        }


# --------------------------------------------------------------------- 审核上下文
def canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def compute_content_hash(draft: Any) -> str:
    """内容版本哈希。

    只覆盖"会被读者看到的部分"，不含 ``generated_by`` 等元数据 —— 否则
    换个模型重生成同样的文本会产生新版本号，导致无意义的复审。
    """
    payload = {
        "content_type": getattr(draft, "content_type", ""),
        "title": getattr(draft, "title", ""),
        "body": getattr(draft, "body", ""),
        "summary": getattr(draft, "summary", ""),
        "opening": getattr(draft, "opening", ""),
        "video_caption": getattr(draft, "video_caption", ""),
        "tags": list(getattr(draft, "tags", []) or []),
        "subheadings": getattr(draft, "subheadings", []) or [],
        "facts": getattr(draft, "facts", []) or [],
        "shots": getattr(draft, "shots", []) or [],
        "subtitles": list(getattr(draft, "subtitles", []) or []),
        "material_requirements": list(getattr(draft, "material_requirements", []) or []),
        "cover_requirement": getattr(draft, "cover_requirement", ""),
    }
    return sha256_text(canonical_json(payload))


def draft_from_dict(data: Dict[str, Any]) -> Any:
    """从 ``payload.content`` 的重建一个草稿对象（用于离线复审核对）。

    **只还原字段，不做任何补全**：缺字段就是缺字段，不允许用默认值"补出"内容。
    """
    from ttauto.writer import ContentDraft

    d = data or {}
    return ContentDraft(
        content_type=d.get("content_type") or "",
        title=d.get("title") or "",
        body=d.get("body") or "",
        summary=d.get("summary") or "",
        tags=list(d.get("tags") or []),
        video_caption=d.get("video_caption") or "",
        generated_by=d.get("generated_by") or "",
        extra=dict(d.get("extra") or {}),
        opening=d.get("opening") or "",
        subheadings=list(d.get("subheadings") or []),
        facts=list(d.get("facts") or []),
        shots=list(d.get("shots") or []),
        subtitles=list(d.get("subtitles") or []),
        material_requirements=list(d.get("material_requirements") or []),
        cover_requirement=d.get("cover_requirement") or "",
        source_url=d.get("source_url") or "",
    )


@dataclass
class ReviewContext:
    """一次审核所需的全部输入。**检查器只能读它，不得自己去查库。**"""

    content_id: str
    content_type: str
    version: int
    draft: Any                       # ttauto.writer.ContentDraft
    topic: Dict[str, Any] = field(default_factory=dict)
    generation: Dict[str, Any] = field(default_factory=dict)
    assets: List[Any] = field(default_factory=list)      # MediaAssetRecord 列表
    media_required: bool = False
    media_ready: bool = False
    ruleset: Any = None
    config: Any = None
    budget: Any = None
    mode: str = "dry_run"
    timezone: str = "Asia/Shanghai"
    #: 该体裁是否需要"图像素材"（article 必须，video 必须，micro_post 按配置）
    requires_image: bool = False
    requires_video: bool = False
    content_sha256: str = ""
    #: 本次审核的**参照时钟**（ISO 时间串，空 = 用系统时间）。
    #: V4.2 Phase 1-R：时效判定必须有唯一可注入的"现在"，否则测试会随真实
    #: 日期漂移（此前已有 20 项用例因为夹具写死日期而过线失败）。
    #: 由编排层/测试统一注入，检查器不得各自去取系统时间。
    now: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)
    #: 历史内容指纹池（由编排层注入，检查器不直接读库）
    history_fingerprints: List[Dict[str, Any]] = field(default_factory=list)
    #: D-052 第 2 项：视觉后端（需实现 ``check_image(path, *, topic_text)``）。
    #: None = 未配置，media_checker 维持原 FAIL_CLOSED（视觉项照记未执行）。
    vision: Any = None
    input_revision_id: str = ""

    def __post_init__(self) -> None:
        if not self.content_sha256:
            self.content_sha256 = compute_content_hash(self.draft)

    @property
    def title(self) -> str:
        return str(getattr(self.draft, "title", "") or "")

    @property
    def output_format(self) -> str:
        """D-069：article 的输出格式（草稿 extra.output_format；缺省 article）。"""
        extra = getattr(self.draft, "extra", None) or {}
        fmt = str(extra.get("output_format") or "article") if isinstance(extra, dict) else "article"
        return fmt if self.content_type == "article" else self.content_type

    @property
    def limits_key(self) -> str:
        """D-069：取长度阈值用的键。article+weitoutiao → weitoutiao，其余 = content_type。"""
        if self.content_type == "article" and self.output_format == "weitoutiao":
            return "weitoutiao"
        return self.content_type

    @property
    def body(self) -> str:
        return str(getattr(self.draft, "body", "") or "")

    @property
    def text(self) -> str:
        fn = getattr(self.draft, "text_for_review", None)
        if callable(fn):
            return str(fn())
        return "\n".join([self.title, self.body])

    @property
    def is_publish_mode(self) -> bool:
        return str(self.mode or "").lower() == "publish"

    def paragraphs(self) -> List[str]:
        raw = self.body.replace("\r\n", "\n")
        return [p.strip() for p in raw.split("\n\n") if p.strip()]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_id": self.content_id,
            "content_type": self.content_type,
            "version": self.version,
            "content_sha256": self.content_sha256,
            "mode": self.mode,
            "media_required": self.media_required,
            "media_ready": self.media_ready,
            "requires_image": self.requires_image,
            "requires_video": self.requires_video,
            "title": self.title,
            "asset_ids": [str(getattr(a, "asset_id", "")) for a in self.assets],
        }


# --------------------------------------------------------------------- 审核记录
@dataclass
class ReviewDecision:
    decision: str
    reasons: List[str] = field(default_factory=list)
    blocking_codes: List[str] = field(default_factory=list)
    #: 是否需要人工介入（与 decision 分开，便于统计"人工审核数"）
    needs_human: bool = False
    revision_round: int = 0

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ValueError(f"未知判定：{self.decision!r}")

    @property
    def releases(self) -> bool:
        """只有 PASS 才允许放行。"""
        return self.decision == DECISION_PASS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision,
            "releases": self.releases,
            "reasons": list(self.reasons),
            "blocking_codes": list(self.blocking_codes),
            "needs_human": self.needs_human,
            "revision_round": self.revision_round,
        }


@dataclass
class ReviewRecord:
    """§14 要求的逐条审核报告。**append-only，永不覆盖。**"""

    content_id: str
    content_type: str
    version: int
    content_sha256: str
    prompt_version: str = ""
    model_version: str = ""
    ruleset_version: str = ""
    review_time: str = ""
    source_evidence: Dict[str, Any] = field(default_factory=dict)
    fact_check_results: List[Dict[str, Any]] = field(default_factory=list)
    originality_results: Dict[str, Any] = field(default_factory=dict)
    compliance_results: Dict[str, Any] = field(default_factory=dict)
    media_results: Dict[str, Any] = field(default_factory=dict)
    license_results: Dict[str, Any] = field(default_factory=dict)
    quality_score: Dict[str, Any] = field(default_factory=dict)
    reviewer_results: Dict[str, Any] = field(default_factory=dict)
    checks: List[Dict[str, Any]] = field(default_factory=list)
    final_decision: str = ""
    blocking_reasons: List[str] = field(default_factory=list)
    revision_round: int = 0
    #: 本次审核消耗的模型调用（§11 要求逐次记录）
    model_calls: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    #: 审核流程是否完整跑完（中断时必须为 False）
    completed: bool = False
    interrupted_reason: str = ""
    #: 本次审核链耗时（毫秒）。§16 的"审核平均耗时"只能从这里算，
    #: 用文件 mtime 去凑是估算，估算不能当指标。
    elapsed_ms: int = 0
    input_revision_id: str = ""

    @property
    def releases(self) -> bool:
        return (self.completed and self.final_decision == DECISION_PASS
                and not self.blocking_reasons)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_id": self.content_id,
            "content_type": self.content_type,
            "version": self.version,
            "content_sha256": self.content_sha256,
            "prompt_version": self.prompt_version,
            "model_version": self.model_version,
            "ruleset_version": self.ruleset_version,
            "review_time": self.review_time,
            "source_evidence": self.source_evidence,
            "fact_check_results": self.fact_check_results,
            "originality_results": self.originality_results,
            "compliance_results": self.compliance_results,
            "media_results": self.media_results,
            "license_results": self.license_results,
            "quality_score": self.quality_score,
            "reviewer_results": self.reviewer_results,
            "checks": self.checks,
            "final_decision": self.final_decision,
            "blocking_reasons": list(self.blocking_reasons),
            "revision_round": self.revision_round,
            "model_calls": self.model_calls,
            "notes": list(self.notes),
            "completed": self.completed,
            "interrupted_reason": self.interrupted_reason,
            "elapsed_ms": self.elapsed_ms,
            "input_revision_id": self.input_revision_id,
        }


def decide(
    checks: Sequence[CheckResult],
    *,
    score: Optional[QualityScore] = None,
    high_risk: bool = False,
    revision_round: int = 0,
    revision_available: bool = False,
    pass_min: int = 90,
) -> ReviewDecision:
    """把检查结果收敛成一个判定。

    顺序即优先级（**硬闸门永远优先于分数**，§10）：

    1. 正常运行过的检查器给出 blocking finding → REJECT（分数再高也不放行）
    2. 检查器 ERROR（含"第二模型不可用"）→ BLOCKED（fail closed，§15）
    3. 高风险领域（医疗/金融/法律/政治/突发）→ FAIL_CLOSED（自动淘汰，V4.0）
    4. NEEDS_REVIEW → FAIL_CLOSED（无法自动核验即淘汰，V4.0）
    5. 有 major finding 且还能改 → REVISE
    6. 分数落在 80-89 → REVISE；70-79 → REVISE（改写）；<70 → REJECT
    7. 其余 → PASS

    第 1 步与第 2 步的区分不是措辞问题：**REJECT 表示"内容不合格"，
    BLOCKED 表示"审核没做完，不能放行"**。把"第二模型不可用"报成 REJECT，
    会让人以为内容本身有问题，从而去改内容而不是去补审核能力 —— 判断被误导。

    V4.0 起，NEEDS_HUMAN 不再是自动审核的正常终点：原"转人工"的路径
    （高风险 / 无法核验 / 无法安全自动修复）一律落到 FAIL_CLOSED——
    不确定即淘汰，不设人工兜底。NEEDS_HUMAN 仅保留作兼容枚举。
    """
    # 只统计"真的跑完了"的检查器给出的否决；ERROR 检查器自带的 blocking
    # finding 是"无法核验"，归 BLOCKED 那一类。
    blocking = [f for c in checks if c.status != CHECK_ERROR
                for f in c.blocking_findings]
    if blocking:
        return ReviewDecision(
            DECISION_REJECT,
            reasons=[f"{f.code}@{f.location}: {f.message}" for f in blocking],
            blocking_codes=sorted({f.code for f in blocking}),
            revision_round=revision_round,
        )

    errored = [c for c in checks if c.status == CHECK_ERROR]
    if errored:
        return ReviewDecision(
            DECISION_BLOCKED,
            reasons=[f"{c.checker}: {c.error or '检查器异常'}" for c in errored],
            blocking_codes=sorted({f.code for c in errored for f in c.findings}),
            needs_human=True,
            revision_round=revision_round,
        )

    # V4.0：高风险领域不再转人工，直接 FAIL_CLOSED 淘汰。
    # 模型没有资格自我批准医疗/金融/法律/政治/突发等内容，也不设人工兜底环节。
    if high_risk:
        return ReviewDecision(
            DECISION_FAIL_CLOSED,
            reasons=["命中高风险领域（医疗/金融/法律/政治/突发事件），"
                     "系统无权自我放行，按不确定即淘汰处理"],
            revision_round=revision_round,
        )

    pending = [c for c in checks if c.status == CHECK_NEEDS_REVIEW]
    if pending:
        return ReviewDecision(
            DECISION_FAIL_CLOSED,
            reasons=[f"{c.checker} 无法完成自动核验：" +
                     "；".join(f.message for f in c.findings[:3]) for c in pending],
            blocking_codes=sorted({f.code for c in pending for f in c.findings}),
            revision_round=revision_round,
        )

    majors = [f for c in checks for f in c.findings if f.severity == SEVERITY_MAJOR]
    if score is not None:
        band = score.band
        # 及格线只允许往上调（90→95）。调高之后，落在 [90, pass_min) 的内容
        # 不算过，按"修改后复审"处理 —— 否则配置了等于没配置。
        if band == "PASS_CANDIDATE" and score.total < int(pass_min):
            band = "REVISE_ONCE"
        if band == "REJECT":
            return ReviewDecision(
                DECISION_REJECT,
                reasons=[f"质量分 {score.total} < 70，直接拒绝"],
                revision_round=revision_round,
            )
        if band in ("REVISE_ONCE", "REWRITE"):
            if revision_available:
                return ReviewDecision(
                    DECISION_REVISE,
                    reasons=[f"质量分 {score.total} 落在 {band} 带，需修改后复审"]
                            + [f"{f.code}: {f.message}" for f in majors[:5]],
                    blocking_codes=sorted({f.code for f in majors}),
                    revision_round=revision_round,
                )
            return ReviewDecision(
                DECISION_FAIL_CLOSED,
                reasons=[f"质量分 {score.total} 需修改但修改轮次已用尽，"
                         "无法自动修复，按淘汰处理"],
                revision_round=revision_round,
            )

    if majors:
        if revision_available:
            return ReviewDecision(
                DECISION_REVISE,
                reasons=[f"{f.code}: {f.message}" for f in majors[:5]],
                blocking_codes=sorted({f.code for f in majors}),
                revision_round=revision_round,
            )
        return ReviewDecision(
            DECISION_FAIL_CLOSED,
            reasons=["存在未修复的重要缺陷且修改轮次已用尽，"
                     "无法安全自动修复，按淘汰处理"] +
                    [f"{f.code}: {f.message}" for f in majors[:5]],
            revision_round=revision_round,
        )

    return ReviewDecision(DECISION_PASS, reasons=["全部检查通过"],
                          revision_round=revision_round)


__all__ = [
    "SEVERITY_BLOCKING", "SEVERITY_MAJOR", "SEVERITY_MINOR", "SEVERITY_INFO",
    "SEVERITIES", "SEVERITY_WEIGHT",
    "CHECK_PASS", "CHECK_FAIL", "CHECK_NEEDS_REVIEW", "CHECK_NOT_APPLICABLE",
    "CHECK_ERROR", "CHECK_STATUSES",
    "DECISION_PASS", "DECISION_REVISE", "DECISION_REJECT", "DECISION_NEEDS_HUMAN",
    "DECISION_BLOCKED", "DECISION_FAIL_CLOSED", "DECISIONS",
    "FACT_VERIFIED", "FACT_PARTIALLY_VERIFIED", "FACT_UNVERIFIED",
    "FACT_CONTRADICTED", "FACT_OUTDATED", "FACT_NOT_APPLICABLE", "FACT_STATUSES",
    "CLAIM_NUMBER", "CLAIM_DATE", "CLAIM_QUOTE", "CLAIM_ATTRIBUTION",
    "CLAIM_PERSON", "CLAIM_EVENT", "CLAIM_GENERIC",
    "Finding", "CheckResult", "ClaimResult", "ScoreItem", "QualityScore",
    "ReviewContext", "ReviewDecision", "ReviewRecord",
    "canonical_json", "sha256_text", "compute_content_hash", "decide",
    "draft_from_dict",
]
