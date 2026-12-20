"""§11 多模型独立复审：**换一个模型重新看一遍，而不是让同一个模型自查。**

五条硬约束（任何一条破了，这个模块就没有意义）：

1. **生成者与复审者必须是不同的模型**（provider 与 model 至少一项不同）。
   同一模型自查不算独立复审，会直接判为"不可用"。
2. **复审者看不到生成者的评分。** 提示词里只放正文 + 已知事实 + 素材授权摘要，
   一个字都不提"质量分 92"这种锚定信息。
3. **复审者自己重新读正文与证据**，不复用生成侧的 claim 结论。
4. **冲突不许取平均。** 两方结论不一致时，取更保守的一方 + 转人工。
5. **不可用就如实标记** ``SECOND_REVIEW_UNAVAILABLE``，绝不允许伪造一条"已复审"。

模型输出解析失败、超时、返回结构不符 → ``CheckResult.error``（fail closed）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .config import PURPOSE_REVIEW, ReviewBudget, BudgetExceeded
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    Finding,
    ReviewContext,
)
from .fact_checker import build_evidence_text

CHECKER = "independent_reviewer"

SECOND_REVIEW_SYSTEM = """你是独立的内容复审员，职责是挑出前一位编辑漏掉的问题。
你不参与写作，也不评价作者的水平。你只做三件事：

1. 重新阅读正文与【已知事实】，独立判断文中每一处具体断言能否被已知事实支持。
2. 反向检查：找出"文中说了、但已知事实里没有"的内容（尤其是数字、日期、引语、
   机构表态、因果结论）。
3. 检查是否存在标题与正文不一致、绝对化断言、无依据推测。

铁律：
- 不得因为"内容读起来通顺"就判定通过。
- 不得补充或改写正文，只指出问题。
- 只输出 JSON，不要输出解释文字。

severity 的含义（**必须按后果选，不许一律给 blocking**）：
- ``blocking``：事实造假（编造数字/引语/事件）、标题严重失实、内容违法明确。
  这类必须直接拒绝，改一改也不行。
- ``major``：需要人来判断或补材料才能定的事——例如授权不明、医疗/金融等高风险领域
  的表述是否合规、口说无凭的专家引语。这类应转人工，**不代替人定罪**。
- ``minor``：不影响放行的表述质量问题。

如果一条问题你判断不了该不该拒，就用 ``major`` 并把 verdict 给 NEEDS_HUMAN。
把"需要人判断的事"标成 blocking，等于让机器替人下结论，这是越权。
"""

SECOND_REVIEW_USER = """【体裁】{content_type}
【标题】{title}
【正文】
{body}
{subtitles_block}
【素材授权】（复审必须核对：授权不明不得放行）
{assets_block}
【已知事实】（唯一允许的依据）
{evidence}

请输出：
{{
  "independent_verdict": "PASS | REVISE | REJECT | NEEDS_HUMAN",
  "issues": [
    {{"code": "简短错误码", "severity": "blocking|major|minor",
      "location": "title|body#段号|subtitles#序号|assets",
      "evidence": "原文摘录（不得改写）",
      "reason": "为什么这是问题",
      "suggestion": "怎么改"}}
  ],
  "unsupported_claims": ["文中不受已知事实支持的断言"],
  "title_body_consistent": true|false
}}"""


def assets_block(ctx: ReviewContext) -> str:
    """把素材授权状态压成复审员能读的几行。

    V3.3 实测发现：原提示词里**完全没有素材授权信息**，复审员看不到
    ``rights_status=unknown``，于是"授权不明"这一类它必然漏判。
    这不属于"复审员判断失误"，属于提示词缺料 —— 必须补上。
    """
    assets = list(getattr(ctx, "assets", []) or [])
    if not assets:
        if getattr(ctx, "media_required", False):
            return "（该体裁必须有素材，但未登记任何素材）"
        return "（无素材）"
    lines = []
    for i, a in enumerate(assets, 1):
        lines.append(
            f"{i}. 类型={getattr(a, 'media_type', '') or '?'} "
            f"授权状态={getattr(a, 'rights_status', '') or 'unknown'} "
            f"核验={getattr(a, 'verification_status', '') or '(空)'} "
            f"授权证明={getattr(a, 'license_evidence', '') or '(空)'} "
            f"限制={getattr(a, 'usage_restrictions', '') or '(空)'}")
    return "\n".join(lines)


#: 证据字段的中文标签。裸值一排数字没人看得懂，复审员也分不清
#: 哪个是热度、哪个是排名 —— V3.3 实测的提示词就是裸值。
_EVIDENCE_LABELS = (
    ("title", "选题标题"),
    ("source", "来源渠道"),
    ("source_url", "来源链接"),
    ("collected_at", "采集时间"),
    ("trend_id", "热点 ID"),
    ("hot_value", "热度值"),
    ("rank", "榜单排名"),
)


def labeled_evidence(topic: Dict[str, Any]) -> str:
    """带标签的证据块。只做展示，不改变 ``fact_checker`` 的判定口径。"""
    topic = topic or {}
    lines = []
    for key, label in _EVIDENCE_LABELS:
        val = topic.get(key)
        if val not in (None, ""):
            lines.append(f"{label}：{val}")
    return "\n".join(lines) if lines else "（无）"


@dataclass
class SecondReviewOutput:
    available: bool
    verdict: str = ""
    issues: List[Finding] = field(default_factory=list)
    unsupported: List[str] = field(default_factory=list)
    title_body_consistent: Optional[bool] = None
    model: str = ""
    provider: str = ""
    simulated: bool = False
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "verdict": self.verdict,
            "issue_count": len(self.issues),
            "issues": [i.to_dict() for i in self.issues],
            "unsupported_claims": list(self.unsupported),
            "title_body_consistent": self.title_body_consistent,
            "model": self.model,
            "provider": self.provider,
            "simulated": self.simulated,
            "error": self.error,
        }


def _is_simulated(client: Any) -> bool:
    name = type(client).__name__.lower()
    spec = getattr(client, "spec", None)
    return ("mock" in name or "fake" in name or "stub" in name
            or getattr(spec, "source", None) == "offline-fixture"
            or getattr(spec, "provider", None) == "offline-loopback")


class SecondReviewer:
    """第二模型复审器。"""

    def __init__(
        self,
        client: Any = None,
        *,
        generator_model: str = "",
        generator_provider: str = "",
        timezone: str = "Asia/Shanghai",
    ) -> None:
        self.client = client
        self.generator_model = (generator_model or "").strip()
        self.generator_provider = (generator_provider or "").strip()
        self.timezone = timezone

    # ---- 可用性 ----
    @property
    def available(self) -> bool:
        if self.client is None:
            return False
        spec = getattr(self.client, "spec", None)
        if spec is None:
            return False
        model = str(getattr(spec, "model", "") or "")
        provider = str(getattr(spec, "provider", "") or "")
        if not model and not provider:
            return False
        # 必须与生成模型不同：同模型自查不是独立复审
        if model == self.generator_model and provider == self.generator_provider:
            return False
        return True

    def unavailable_reason(self) -> str:
        if self.client is None:
            return "未配置第二模型客户端"
        spec = getattr(self.client, "spec", None)
        if spec is None:
            return "第二模型客户端缺少 spec"
        model = str(getattr(spec, "model", "") or "")
        provider = str(getattr(spec, "provider", "") or "")
        if model == self.generator_model and provider == self.generator_provider:
            return (f"第二模型与生成模型相同（{provider}/{model}），"
                    "同一模型自查不构成独立复审")
        return "未知原因"

    # ---- 主流程 ----
    def review(self, ctx: ReviewContext, *,
               budget: Optional[ReviewBudget] = None,
               simulated_ok: bool = True) -> CheckResult:
        if not self.available:
            return CheckResult(
                checker=CHECKER, status="ERROR",
                error=f"SECOND_REVIEW_UNAVAILABLE: {self.unavailable_reason()}",
                findings=[Finding(
                    code="SECOND_REVIEW_UNAVAILABLE",
                    message=f"第二模型复审不可用：{self.unavailable_reason()}",
                    severity=SEVERITY_BLOCKING, location="review",
                    suggestion="配置一个与生成模型不同的模型；或由人工完成独立复审",
                    basis="§11：不得假装完成了第二模型审核",
                    checker=CHECKER)],
                data={"available": False, "reason": self.unavailable_reason()})

        spec = self.client.spec
        model = str(getattr(spec, "model", "") or "")
        provider = str(getattr(spec, "provider", "") or "")

        simulated = _is_simulated(self.client)
        if simulated and (simulated_ok is not True or getattr(ctx, "mode", "dry_run") != "dry_run"):
            return CheckResult(
                checker=CHECKER, status="ERROR",
                error="SECOND_REVIEW_SIMULATED: 模拟复审不能用于真实审核",
                findings=[Finding(
                    code="SECOND_REVIEW_SIMULATED", message="模拟复审不允许执行",
                    severity=SEVERITY_BLOCKING, location="review",
                    suggestion="使用经授权的真实独立复审模型或转人工",
                    basis="§11：模拟结果不得作为真实复审依据", checker=CHECKER)],
                data={"available": False, "simulated": True, "model": model, "provider": provider})

        if budget is not None:
            try:
                budget.reserve(PURPOSE_REVIEW, model=model, provider=provider,
                               simulated=simulated,
                               note="independent second review")
            except BudgetExceeded as exc:
                return CheckResult(
                    checker=CHECKER, status="ERROR",
                    error=f"SECOND_REVIEW_BUDGET_EXCEEDED: {exc}",
                    findings=[Finding(
                        code="SECOND_REVIEW_BUDGET_EXCEEDED",
                        message=f"复审调用预算已用尽：{exc}",
                        severity=SEVERITY_BLOCKING, location="review",
                        suggestion="等待下一轮或转人工复审",
                        basis="§11：单条内容最多 2 次常规审核调用",
                        checker=CHECKER)],
                    data={"available": False, "simulated": simulated, "model": model, "provider": provider})

        subs = list(getattr(ctx.draft, "subtitles", []) or [])
        subtitles_block = ("【字幕】\n" + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(subs))
                           if subs else "")
        prompt = SECOND_REVIEW_USER.format(
            content_type=ctx.content_type,
            title=ctx.title,
            body=ctx.body,
            subtitles_block=subtitles_block,
            assets_block=assets_block(ctx),
            evidence=labeled_evidence(ctx.topic or {})[:4000],
        )

        from ttauto.writer.model_client import ModelBudgetBlocked
        from ttauto.writer.service import extract_json_object
        try:
            chat = self.client.chat(SECOND_REVIEW_SYSTEM, prompt, json_mode=True)
            data = extract_json_object(getattr(chat, "text", "") or "")
        except ModelBudgetBlocked:
            return CheckResult(
                checker=CHECKER, status="ERROR",
                error="SECOND_REVIEW_BUDGET_BLOCKED: 复审预算准入未通过",
                findings=[Finding(
                    code="SECOND_REVIEW_BUDGET_BLOCKED", message="复审预算拒绝，未发送模型请求",
                    severity=SEVERITY_BLOCKING, location="review",
                    suggestion="核对账单和调用身份，或转人工复审",
                    basis="费用未核对或准入拒绝时不得继续派发", checker=CHECKER)],
                data={"available": False, "simulated": simulated, "budget_blocked": True,
                      "model": model, "provider": provider})
        except Exception as exc:
            return CheckResult(
                checker=CHECKER, status="ERROR",
                error=f"第二模型复审调用/解析失败：{type(exc).__name__}",
                findings=[Finding(
                    code="SECOND_REVIEW_FAILED",
                    message=f"第二模型复审失败：{type(exc).__name__}",
                    severity=SEVERITY_BLOCKING, location="review",
                    suggestion="重试或转人工",
                    basis="§15：模型超时/JSON 不可解析必须默认不通过",
                    checker=CHECKER)],
                data={"available": False, "simulated": simulated, "model": model, "provider": provider})

        if budget is not None and budget.calls:
            budget.calls[-1]["tokens"] = int(
                (getattr(chat, "usage", {}) or {}).get("total_tokens", 0) or 0)
            budget.calls[-1]["latency_ms"] = int(getattr(chat, "latency_ms", 0) or 0)

        # A successful transport/JSON parse is not an affirmative review verdict.
        verdict = data.get("independent_verdict") if isinstance(data, dict) else None
        if (not isinstance(verdict, str)
                or verdict.upper() not in ("PASS", "REVISE", "REJECT", "NEEDS_HUMAN")
                or ("issues" in data and (not isinstance(data["issues"], list)
                    or any(not isinstance(item, dict) for item in data["issues"])))
                or ("unsupported_claims" in data and (not isinstance(data["unsupported_claims"], list)
                    or any(not isinstance(item, str) for item in data["unsupported_claims"])))
                or ("title_body_consistent" in data and type(data["title_body_consistent"]) is not bool)):
            return CheckResult.errored(CHECKER, "SECOND_REVIEW_INVALID_RESPONSE")

        out = SecondReviewOutput(
            available=True, model=model, provider=provider,
            simulated=simulated,
            verdict=verdict.upper(),
            unsupported=[str(x) for x in (data.get("unsupported_claims") or [])],
            title_body_consistent=data.get("title_body_consistent"),
        )
        for item in (data.get("issues") or []):
            if not isinstance(item, dict):
                continue
            sev = str(item.get("severity") or "major").lower()
            if sev not in ("blocking", "major", "minor", "info"):
                sev = "major"
            out.issues.append(Finding(
                code=str(item.get("code") or "SECOND_REVIEW_ISSUE"),
                message=str(item.get("reason") or item.get("suggestion") or "复审提出问题"),
                severity=sev, location=str(item.get("location") or ""),
                evidence=str(item.get("evidence") or "")[:200],
                suggestion=str(item.get("suggestion") or ""),
                basis="第二模型独立复审", checker=CHECKER))

        # 复审者判定 REJECT，但没给具体 issue：也要留一条否决
        if out.verdict == "REJECT" and not any(i.blocks_release for i in out.issues):
            out.issues.append(Finding(
                code="SECOND_REVIEW_REJECT", message="第二模型独立复审判定为 REJECT",
                severity=SEVERITY_BLOCKING, location="review", evidence="",
                suggestion="按复审意见修改后重跑", basis="§11 独立复审",
                checker=CHECKER))

        data_out = {"available": True, "model": model, "provider": provider,
                    "simulated": out.simulated, "second_review": out.to_dict()}

        if out.verdict == "REJECT" or any(i.blocks_release for i in out.issues):
            return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                               findings=out.issues, data=data_out)
        if (out.verdict in ("REVISE", "NEEDS_HUMAN") or out.issues
                or out.unsupported or out.title_body_consistent is False):
            return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                               findings=out.issues, data=data_out)
        return CheckResult(checker=CHECKER, status=CHECK_PASS, data=data_out)


def merge_conflict(first: CheckResult, second: CheckResult) -> List[Finding]:
    """两方结论冲突时**取更保守的一方**，并显式记录冲突。

    §11："冲突不得取平均"。平均会把"一个说有问题一个说没问题"变成"轻微问题"，
    正好掩盖了最需要人看的那部分。
    """
    findings: List[Finding] = []
    first_bad = first is not None and not first.passed
    second_bad = second is not None and not second.passed
    if first_bad != second_bad:
        findings.append(Finding(
            code="SECOND_REVIEW_CONFLICT",
            message="生成侧审核与第二模型复审结论不一致，已按更保守的一方处理",
            severity=SEVERITY_MAJOR, location="review",
            evidence=f"first={first.status if first else 'N/A'};"
                     f"second={second.status if second else 'N/A'}",
            suggestion="转人工裁决，不得取平均分",
            basis="§11：冲突必须升级而不是平均", checker=CHECKER))
    return findings


__all__ = ["SecondReviewer", "SecondReviewOutput", "merge_conflict",
           "SECOND_REVIEW_SYSTEM", "SECOND_REVIEW_USER", "assets_block",
           "labeled_evidence", "CHECKER"]
