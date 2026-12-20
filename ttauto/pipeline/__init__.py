"""内容流水线：把「已采集选题」推进到「可发布候选」。

严格复用阶段 2 的任务状态机，不新增状态、不绕过转换规则：

    COLLECTED ─(选题)→ SELECTED ─(生成)→ CONTENT_GENERATED
              ─(校验通过)→ QUALITY_PASSED ─(素材就绪)→ READY

任何一步不达标都会停在明确状态并写入失败原因，**绝不谎报到达 READY**。

本阶段只推进到 READY，不触发任何发布动作（dry_run）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..media import MediaService
from ..queue import (
    BLOCKED,
    COLLECTED,
    CONTENT_GENERATED,
    FAILED,
    QUALITY_PASSED,
    READY,
    SELECTED,
    InvalidTransitionError,
    TaskQueue,
    TopicReviewBlocked,
)
from ..queue import topic_review
from ..timeutil import now_iso
from ..validator import content_fingerprint, validate_generated_content
from ..writer import CONTENT_TYPES, ContentDraft
from ..writer.service import PROMPT_VERSION, ContentGenerationService, GenerationResult
from .history import load_review_history

logger = logging.getLogger("ttauto.pipeline")


def qualification_block(task: Any) -> str:
    """Check original collected material only, before spending a generation attempt."""
    try:
        from content_quality.topic_qualification import evaluate_collected
        verdict = evaluate_collected(task=task, publish_mode=True)
        if verdict.eligible_for_real_publish is True:
            return ""
        return verdict.code or "TOPIC_QUAL_UNPARSABLE"
    except Exception:
        return "TOPIC_QUAL_UNPARSABLE"


def eligible_pool(queue: TaskQueue, limit: int, skipped: Dict[str, int], *,
                  stale_seconds: int = 900, checkpoint=None) -> List[Any]:
    """Page past stale/ineligible rows without retaining the full queue in RAM."""
    candidates = []
    counts = queue.count_by_status()
    seen = set()
    for offset in range(0, counts[COLLECTED] + counts[SELECTED], 100):
        if checkpoint:
            checkpoint()
        page = queue.list_claimable(limit=100, offset=offset, stale_seconds=stale_seconds)
        for task in page:
            if task.task_id in seen:
                continue
            seen.add(task.task_id)
            code = qualification_block(task)
            if not code and not topic_review.topic_still_fresh(task):
                code = "TOPIC_FRESHNESS_UNCONFIRMED"
            if code:
                skipped[code] = skipped.get(code, 0) + 1
                continue
            candidates.append(task)
            if len(candidates) >= limit:
                return candidates
        if len(page) < 100:
            break
    return candidates


def _build_vision_backend() -> Any:
    """D-052 第 2 项：视觉后端仅在已配置时构建；构建异常按未配置处理（维持原 FAIL_CLOSED）。"""
    try:
        from ..media.ark_vision import build_vision_backend
        return build_vision_backend()
    except Exception:  # noqa: BLE001
        logger.exception("视觉后端构建失败，按未配置处理（视觉项照记未执行）")
        return None

#: 必须有原文正文才允许生成的体裁（V4.2-B1.2 / W-6）。
#: 这是"业务策略"，所以放在编排层而不是写作服务里。
NEWS_BODY_REQUIRED_FOR = frozenset({"article"})


def news_body_requirement(topic: Dict[str, Any], content_type: str) -> str:
    """检查"该体裁是否缺少必需的原文正文"。缺则返回拒绝原因，否则返回空串。

    ## 为什么这是一个**显式断言**而不是"降级为只用标题生成"

    旧行为下，正文采集失败的任务会静默地只用标题+热度值写出一篇稿子。
    它看起来"生成成功"，但整篇内容没有任何原始素材支撑——**这才是最危险的状态**：
    失败是可见的，而"看起来成功但没有依据"是不可见的。

    ## 判定顺序

    1. 不是新闻类任务（载荷无 ``news`` 段）→ 不要求正文（热榜本来就没有）；
    2. 体裁不在 :data:`NEWS_BODY_REQUIRED_FOR` → 不要求；
    3. 来源准入级别为 UNKNOWN / REJECTED → 正文不得进入写作素材 → 等于没有正文；
    4. ``content_status != "OK"`` 或正文为空 → 失败。

    返回的原因是给人看的，必须写清**是哪一条不满足**。
    """
    if content_type not in NEWS_BODY_REQUIRED_FOR:
        return ""
    news = topic.get("news") if isinstance(topic.get("news"), dict) else {}
    if not news:
        return ""
    try:
        from content_quality import source_registry as sr
    except Exception:                              # pragma: no cover
        return ""                                  # 依赖缺失时不额外拦截（C2/C3 仍会判）
    profile = sr.resolve(topic)
    grade = profile.effective_status if profile else sr.SOURCE_UNKNOWN
    if grade not in (sr.SOURCE_APPROVED, sr.SOURCE_KNOWN):
        return (f"该体裁要求原文正文，但来源准入级别为 {grade}"
                f"（{profile.reason if profile else '未解析'}），正文不得进入写作素材")
    status = str(news.get("content_status") or "")
    body = str(news.get("content") or "")
    if status != "OK" or not body.strip():
        return (f"该体裁要求原文正文，但任务没有可用正文"
                f"（content_status={status or '(空)'}，长度={len(body)}）")
    return ""


@dataclass
class PipelineOutcome:
    task_id: str
    content_type: str
    title: str = ""
    ok: bool = False
    final_status: str = ""
    reason: str = ""
    stage: str = ""
    generation_ok: bool = False
    model: str = ""
    model_status: str = ""
    latency_ms: int = 0
    validation_errors: List[str] = field(default_factory=list)
    validation_warnings: List[str] = field(default_factory=list)
    #: 拦截用的**结构化错误码**（如 UNVERIFIED_SPECIFIC_CLAIM），供报告按码聚合，
    #: 不用去解析 validation_errors 的字符串。
    error_codes: List[str] = field(default_factory=list)
    asset_ids: List[str] = field(default_factory=list)
    media_ready: Optional[bool] = None
    content_fingerprint: str = ""
    review: Dict[str, Any] = field(default_factory=lambda: {"status": "NOT_RUN"})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "content_type": self.content_type,
            "title": self.title,
            "ok": self.ok,
            "final_status": self.final_status,
            "reason": self.reason,
            "stage": self.stage,
            "generation_ok": self.generation_ok,
            "model": self.model,
            "model_status": self.model_status,
            "latency_ms": self.latency_ms,
            "validation_errors": list(self.validation_errors),
            "validation_warnings": list(self.validation_warnings),
            "error_codes": list(self.error_codes),
            "asset_ids": list(self.asset_ids),
            "media_ready": self.media_ready,
            "content_fingerprint": self.content_fingerprint,
            "review": dict(self.review),
        }


def _adapter_lookup(config: Any) -> Optional[Dict[str, str]]:
    """从配置构建「实例名 → 适配器类型」映射，用于回填历史任务 adapter_key。"""
    try:
        from ..config import adapter_key_by_name
        return adapter_key_by_name(config)
    except Exception:  # pragma: no cover - 配置读取失败时按无映射处理（fail-closed 仍生效）
        return None


def topic_from_task(task: Any, *, adapter_lookup: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """把队列里的真实热点任务转成创作选题。**不构造任何虚假热点。**

    ``adapter_lookup`` 是「实例名 → 适配器类型」映射（``config.adapter_key_by_name``）。
    用于回填历史任务缺失的 ``adapter_key``：历史任务在字段引入前采集，payload 里
    没有该字段，可信来源判断会误判。权威映射来自 config，不硬编码实例名。
    """
    payload = getattr(task, "payload", None) or {}
    adapter_key = str(payload.get("adapter_key") or "")
    if not adapter_key and adapter_lookup:
        adapter_key = str(adapter_lookup.get(getattr(task, "source", None)) or "")
    # V4.2-B1：把采集侧真实写入的两个证据字段透传给审核侧。
    # 旧实现只透传 6 个字段，导致：
    #   * ``merged_sources``（多源互证）到不了 content_quality → 恒 SINGLE；
    #   * ``news``（新闻正文/原始发布时间/来源身份）到不了 topic_gate →
    #     无法区分"发布时间"与"采集时间"。
    raw_merged = payload.get("merged_sources")
    # V4.2 Phase 1 接线修正：旧实现无条件 ``str(x)``，把采集侧刚写入的**字典**
    # （含 source_host / content_sha256）压成 repr 字符串。后果是
    # ``source_registry.independent_source_count()`` 只能走 ``legacy_string_entry``
    # 分支——按名字去重，同站不同栏目、同正文转载都会被重复计数，
    # "多源互证"失去去重依据。这里保留字典原样，字符串条目照旧透传（向后兼容）。
    merged_sources: List[Any] = []
    if isinstance(raw_merged, (list, tuple, set)):
        for _m in raw_merged:
            if isinstance(_m, dict):
                if _m:
                    merged_sources.append(dict(_m))
            else:
                _s = str(_m or "").strip()
                if _s:
                    merged_sources.append(_s)
    news = payload.get("news")
    return {
        "task_id": task.task_id,
        "trend_id": getattr(task, "trend_id", None),
        "title": getattr(task, "title", None),
        "source": getattr(task, "source", None),
        "adapter_key": adapter_key,
        "source_url": getattr(task, "source_url", None),
        "hot_value": payload.get("hot_value"),
        "rank": payload.get("rank"),
        "collected_at": payload.get("collected_at"),
        "extra": payload.get("extra") or {},
        "merged_sources": merged_sources,
        "news": news if isinstance(news, dict) else {},
    }


class ContentPipeline:
    """选题 → 生成 → 校验 → 素材 → 队列状态推进。"""

    def __init__(
        self,
        config: Any,
        queue: TaskQueue,
        generator: ContentGenerationService,
        media_service: Optional[MediaService] = None,
        *,
        review: Optional[Any] = None,
        illustrator: Optional[Any] = None,
        logo_stripper: Optional[Any] = None,
        now: str = "",
        offline_budget=None,
        approved_budget=None,
    ) -> None:
        self.config = config
        self.queue = queue
        self.generator = generator
        if offline_budget is not None and approved_budget is not None:
            raise ValueError("choose one budget adapter")
        self.task_budget = approved_budget if approved_budget is not None else offline_budget
        self.media = media_service
        self.timezone = config.app.timezone
        self.forbid_specifics = getattr(config.llm, "forbid_unverified_specifics", True)
        #: V3.2 审核编排器。为 None 时走旧链路（仅供既有单元测试与回滚）。
        #: 生产路径由 scheduler.runner 注入，此时**未通过审核的内容不可能到 READY**。
        self.review = review
        #: 图文配图：合格抖音图（已授权+去 logo）优先，不足再用 AI 自有配图。
        #: 默认 None：不尝试 AI；去 logo 无法核验则排除抖音候选（失败关闭）。
        #: 不改授权标记。既有测试不注入 illustrator，行为与接入前一致。
        self.illustrator = illustrator
        self.logo_stripper = logo_stripper
        #: 审核参照时钟（ISO 串）。空则 ReviewContext.now 为空，下游用系统时间。
        self.now = str(now or "")

    # ------------------------------------------------------------------
    def _ensure_topic_media(self, task: Any, topic: Dict[str, Any]) -> List[str]:
        """把热点自带的平台图片链接登记为「仅链接、授权未知」的素材。

        这一步**不会下载任何文件**，只是让权益闸门有可评估的对象。
        """
        if self.media is None:
            return []
        extra = topic.get("extra") or {}
        cover = extra.get("word_cover") or extra.get("image")
        if not cover:
            return []
        result = self.media.register_platform_media(
            source_url=str(cover),
            media_type="image",
            trend_id=topic.get("trend_id"),
            source_platform=str(topic.get("source") or ""),
        )
        return [result.record.asset_id]

    # ------------------------------------------------------------------
    def _run_review(self, *, task_id: str, content_type: str, draft: Any,
                    topic: Dict[str, Any], gen_meta: Dict[str, Any],
                    readiness: Any, requires_media: bool,
                    input_revision_id: str = "",
                    budget_revision=None,
                    publish_asset_ids: Optional[List[str]] = None,
                    history_fingerprints: Optional[List[Dict[str, Any]]] = None) -> Optional[Any]:
        """调 V3.2 审核编排器；调用方必须阻止缺失审核结果。"""
        try:
            from content_quality.models import ReviewContext
        except Exception:  # pragma: no cover - 审核包缺失时按未通过处理
            logger.exception("content_quality 不可用，拒绝放行")
            return None

        assets: List[Any] = []
        if readiness is not None:
            # 仅当本轮已选定可发布的自有/合格抖音图时，审核只看这些候选，
            # 避免「仅链接、授权未知」的转载图把整篇挡住——那些图仍登记为 unknown，不得发布。
            # 未选定（publish_asset_ids 为空）时保持原行为（candidates+blocked），不放宽。
            if publish_asset_ids:
                wanted = set(publish_asset_ids)
                for item in list(getattr(readiness, "candidates", []) or []):
                    if getattr(item, "asset_id", None) and item.asset_id in wanted:
                        assets.append(item)
            else:
                for attr in ("candidates", "blocked"):
                    for item in getattr(readiness, attr, []) or []:
                        if getattr(item, "asset_id", None):
                            assets.append(item)

        ctx = ReviewContext(
            content_id=task_id,
            input_revision_id=input_revision_id,
            content_type=content_type,
            version=1,
            draft=draft,
            topic=topic,
            generation=gen_meta,
            history_fingerprints=list(history_fingerprints or []),
            assets=assets,
            media_required=requires_media,
            media_ready=bool(getattr(readiness, "has_candidate", False)),
            mode=str(getattr(self.config.app, "mode", "dry_run")),
            timezone=self.timezone,
            requires_image=content_type == "article",
            requires_video=content_type == "video",
            # D-051 第 1 项：把稿件 extra 中严格为 True 的 ai_label_applied 透传给
            # policy_checker（正文固定标识仍独立核验，只有 extra 不放行）。
            extra=({"ai_label_applied": True}
                   if (getattr(draft, "extra", None) or {}).get("ai_label_applied") is True
                   else {}),
            now=str(getattr(self, "now", "") or ""),
            # D-052 第 2 项：视觉后端仅在已配置时注入；未配置为 None，维持原 FAIL_CLOSED。
            vision=None if self.task_budget is not None else _build_vision_backend(),
        )
        try:
            reviewer = self.review
            if self.task_budget is not None:
                # Keep the shared orchestrator immutable; do not fall back to
                # any configured external reviewer when a fixture is selected.
                from copy import copy
                from content_quality.independent_reviewer import SecondReviewer
                reviewer = copy(self.review)
                reviewer.second_reviewer = None
                if self.task_budget.review_model is not None:
                    # The existing orchestrator runs one independent model
                    # review after any local rule-based revisions.
                    client = self.task_budget.client_for(self.queue, budget_revision, "review")
                    reviewer.second_reviewer = SecondReviewer(
                        client, generator_model=self.task_budget.model,
                        generator_provider=client.spec.provider, timezone=self.timezone)
            return reviewer.review(ctx)
        except Exception as exc:
            logger.exception("审核编排异常 task=%s", task_id)
            from content_quality.models import (  # noqa: F401
                DECISION_BLOCKED, ReviewDecision, ReviewOutcome, ReviewRecord)
            from ttauto.timeutil import now_iso as _now_iso

            rec = ReviewRecord(
                content_id=task_id, content_type=content_type, version=1,
                content_sha256=ctx.content_sha256, review_time=_now_iso(self.timezone),
                final_decision=DECISION_BLOCKED, completed=False,
                blocking_reasons=[f"REVIEW_EXCEPTION: {type(exc).__name__}: {exc}"],
                interrupted_reason=f"{type(exc).__name__}: {exc}",
            )
            return ReviewOutcome(
                record=rec,
                decision=ReviewDecision(DECISION_BLOCKED,
                                        reasons=[rec.interrupted_reason],
                                        needs_human=True),
                draft=draft, version=1, sha256=ctx.content_sha256)

    # ------------------------------------------------------------------
    def review_topic(self, task_id: str) -> Dict[str, Any]:
        """对一条任务执行/复用选题审核，返回记录（**不抛异常**）。

        供 ``DailyRunner`` 在**领取任务之前**调用：先审后领，审不过就不领。
        """
        task = self.queue.get_task(task_id)
        if task is None:
            return {"task_id": task_id, "status": "ERROR", "passed": False,
                    "findings": [], "finding_codes": [],
                    "error": "任务不存在，无法审核"}
        try:
            return topic_review.ensure_pass(self.queue, task, config=self.config)
        except TopicReviewBlocked as exc:
            record = dict(exc.record or {})
            record.setdefault("task_id", task_id)
            record.setdefault("status", "FAIL")
            record["passed"] = False
            record.setdefault("finding_codes", [])
            record["reason"] = exc.reason
            return record

    def run_for_task(
        self,
        task_id: str,
        content_type: str,
        *, eligible_only: bool = False,
    ) -> PipelineOutcome:
        if content_type not in CONTENT_TYPES:
            raise ValueError(f"未知内容类型：{content_type}")

        source_revision = None
        if self.review is not None:
            try:
                source_revision = self.queue.get_content_revision(task_id)
            except Exception:
                return PipelineOutcome(task_id=task_id, content_type=content_type,
                                       ok=False, reason="无法确认任务版本", stage="revision")
        task = self.queue.get_task(task_id)
        if task is None:
            return PipelineOutcome(task_id=task_id, content_type=content_type,
                                   ok=False, reason="任务不存在", stage="load")

        outcome = PipelineOutcome(task_id=task_id, content_type=content_type,
                                  title=task.title or "")

        if self.review is not None and source_revision is None:
            outcome.stage = "revision"
            outcome.reason = "任务缺少持久版本"
            return outcome

        mode = str(getattr(getattr(self.config, "app", None), "mode", "dry_run")).strip().lower()
        if self.task_budget is not None:
            try:
                self.task_budget.require_scope(self.queue, mode, content_type)
                if self.review is None:
                    raise ValueError("review is required")
            except Exception:
                outcome.stage = "budget"
                outcome.reason = "受控预算模式限定明确授权的隔离库、微头条及完整审核"
                outcome.error_codes = ["MODEL_BUDGET_BLOCKED"]
                return outcome
        if mode != "dry_run" or eligible_only or self.task_budget is not None:
            code = qualification_block(task)
            if code:
                outcome.stage = "topic_qualification"
                outcome.error_codes = [code]
                outcome.reason = "采集原文资质未通过，未调用写作模型"
                return outcome

        # --- 0) 选题安全审核（V4.1.2 / F-01）---
        # 这一层是"直接调用生产函数"也绕不过去的：run_for_task 是唯一的生成入口，
        # 没有 PASS 记录就不往下走。历史任务同样适用——不会因为缺记录而默认通过。
        try:
            topic_review.ensure_pass(self.queue, task, config=self.config)
        except TopicReviewBlocked as exc:
            outcome.reason = f"选题审核未通过：{exc.reason}"
            outcome.stage = "topic_review"
            outcome.error_codes = list((exc.record or {}).get("finding_codes") or [])
            return outcome

        # --- 1) 选题：COLLECTED → SELECTED ---
        if task.status == COLLECTED:
            try:
                task = self.queue.update_status(task_id, SELECTED,
                                                payload={"content_type": content_type})
            except (InvalidTransitionError, TopicReviewBlocked) as exc:
                outcome.reason = f"选题阶段状态转换被拒绝：{exc}"
                outcome.stage = "select"
                return outcome
        elif task.status != SELECTED:
            outcome.reason = f"任务当前状态为 {task.status}，只有 COLLECTED/SELECTED 可进入生成"
            outcome.stage = "select"
            return outcome

        if self.task_budget is not None:
            try:
                task, source_revision = self.queue.bind_generation_type(
                    task_id, content_type, source_revision)
            except Exception:
                outcome.stage = "revision"
                outcome.reason = "无法为预算调用确认持久化体裁及版本"
                return outcome

        topic = topic_from_task(
            task, adapter_lookup=_adapter_lookup(self.config))
        # --- V4.1.3：挂上官方证据，供 public_event_checker 逐项比对 ---
        # 三种体裁共用同一个 topic，因此文章/图片/视频继承的是**同一批**通报；
        # 各自的核实记录以 content_type + content_fingerprint 区分（见第 4.6 步）。
        try:
            from ..queue import evidence as evidence_store
            topic = evidence_store.attach_to_topic(self.queue, topic)
        except Exception:      # pragma: no cover - 证据库异常按无证据处理
            logger.exception("注入官方证据失败 task=%s", task_id)
        outcome.reason = ""

        # --- 2) 素材链接登记（仅登记，不下载）---
        asset_link_ids = self._ensure_topic_media(task, topic)

        # --- 2.5) 正文必读断言（V4.2-B1.2 / W-6）---
        # 这一步刻意放在 pipeline 而不是 writer：
        #   * writer 是纯函数式服务，不该知道"业务上是否必须有正文"；
        #   * pipeline 是编排层，才拥有该策略；
        #   * 直接调用 generator 仍会因缺上下文而写出低质量稿，但**不会**被误当成
        #     "合格"——校验层 C2/C3 在没有正文时会照旧判编造。
        missing = news_body_requirement(topic, content_type)
        if missing:
            outcome.stage = "material"
            outcome.reason = missing
            outcome.error_codes = ["MaterialMissing"]
            outcome.final_status = FAILED
            try:
                self.queue.update_status(
                    task_id, FAILED, error=missing,
                    payload={"generation": {
                        "ok": False, "status": "FAILED", "error_type": "MaterialMissing",
                        "error": missing, "prompt_version": PROMPT_VERSION,
                    }},
                    content_type=content_type,
                )
            except InvalidTransitionError as exc:      # pragma: no cover
                logger.error("无法标记素材缺失失败：%s", exc)
            return outcome

        # 审核启用时先读取历史；失败不消耗新增生成额度。
        history_fingerprints = []
        history_truncated = False
        if self.review is not None:
            try:
                history_fingerprints, history_truncated = load_review_history(self.queue, task_id)
            except Exception:
                logger.exception("历史稿件读取失败 task=%s", task_id)
                outcome.stage = "review_history"
                outcome.reason = "历史查重资料不可用，停止生成"
                outcome.error_codes = ["REVIEW_HISTORY_UNAVAILABLE"]
                outcome.review = {"status": "HISTORY_UNAVAILABLE"}
                try:
                    self.queue.update_status(task_id, BLOCKED, error=outcome.reason,
                                             payload={"review": {"status": "HISTORY_UNAVAILABLE"}},
                                             content_type=content_type)
                    outcome.final_status = BLOCKED
                except InvalidTransitionError as exc:
                    outcome.reason += f"（状态推进失败：{exc}）"
                return outcome

        # --- 3) 生成 ---
        # D-069：article 体裁按配置选输出格式；默认 article 时调用签名与之前完全相同。
        _fmt = str(getattr(getattr(self.config, "pipeline", None), "output_format", "article") or "article")
        generator = self.generator
        if self.task_budget is not None:
            from ..writer.model_client import ModelBudgetBlocked
            try:
                client = self.task_budget.client_for(self.queue, source_revision, "generate")
                generator = ContentGenerationService(client, timezone=self.timezone,
                    prompt_version=self.generator.prompt_version)
            except ModelBudgetBlocked:
                outcome.stage = "budget"
                outcome.reason = "预算调用的任务身份失效，未派发"
                outcome.model_status = "MODEL_BLOCKED"
                outcome.error_codes = ["MODEL_BUDGET_BLOCKED"]
                return outcome
        if content_type == "article" and _fmt != "article":
            gen: GenerationResult = generator.generate(
                topic, content_type, queue=self.queue, output_format=_fmt)
        else:
            gen = generator.generate(topic, content_type, queue=self.queue)
        gen_meta = {
            "ok": gen.ok,
            "status": gen.status,
            "model_status": gen.model_status,
            "is_ai": True,
            "model": gen.model,
            "provider": gen.provider,
            "model_source": gen.model_source,
            "prompt_version": gen.prompt_version,
            "generated_at": gen.generated_at,
            "latency_ms": gen.latency_ms,
            "usage": gen.usage,
            "trend_id": gen.trend_id,
            "source_url": gen.source_url,
            "error_type": gen.error_type,
            "error": gen.error,
            # 素材清单：回答"这篇文章用了哪份正文、在第几个提示词版本下写的"
            "material": gen.material,
        }
        outcome.generation_ok = gen.ok
        outcome.model = gen.model
        outcome.model_status = gen.model_status
        outcome.latency_ms = gen.latency_ms

        if not gen.ok or gen.draft is None:
            outcome.stage = "generate"
            outcome.reason = f"生成失败（{gen.status}）：{gen.error}"
            outcome.final_status = FAILED
            try:
                self.queue.update_status(
                    task_id, FAILED, error=outcome.reason,
                    payload={"generation": gen_meta, "asset_link_ids": asset_link_ids},
                    content_type=content_type,
                )
            except InvalidTransitionError as exc:  # pragma: no cover
                logger.error("无法标记失败：%s", exc)
            return outcome

        draft: ContentDraft = gen.draft
        outcome.title = draft.title or outcome.title

        # --- 4) 校验 ---
        # 关键：**体裁是否需要素材，与 trend_id 是否存在无关**。
        # 之前写成 `if self.media is not None and topic.get("trend_id")`，
        # 一旦任务没有 trend_id（部分数据源不返回该字段），requires_media 就保持 False，
        # 素材闸门被静默跳过 —— article 会在没有任何素材的情况下进入 READY，
        # 而且 rights_check 还记成 {"ok": true, "required": false}，看起来像通过了。
        # 现在改为：先按体裁判断是否必须有素材，再去取就绪度。
        readiness = None
        requires_media = content_type == "video"
        article_art_meta = None
        publish_asset_ids = None
        qual_meta = None
        if self.media is not None:
            requires_media = requires_media or self.media.requires_media(content_type)
            trend_id = str(topic.get("trend_id") or "").strip()
            if trend_id:
                readiness = self.media.readiness(trend_id)
            if requires_media and content_type == "article":
                from ..media.article_art import SOURCE_AI, SOURCE_DOUYIN, SOURCE_OTHER_OWNED
                from ..media.article_art import apply_article_art_priority
                from ..media.logo_strip import LogoStripService
                _logo = self.logo_stripper
                if _logo is not None and not hasattr(_logo, "evaluate"):
                    _logo = LogoStripService(_logo)
                _art = apply_article_art_priority(
                    self.media, topic, draft=draft,
                    readiness=readiness,
                    requires_media=requires_media,
                    content_type=content_type,
                    task_id=task_id,
                    timezone=self.timezone,
                    logo_service=_logo,
                    illustrator=self.illustrator,
                )
                article_art_meta = _art.to_dict()
                if _art.readiness is not None:
                    readiness = _art.readiness
                if _art.source in (SOURCE_AI, SOURCE_DOUYIN, SOURCE_OTHER_OWNED) and _art.publish_asset_ids:
                    publish_asset_ids = list(_art.publish_asset_ids)

        validation = validate_generated_content(
            draft, topic, gen_meta,
            queue=self.queue, task_id=task_id,
            readiness=readiness, requires_media=requires_media,
            forbid_unverified_specifics=self.forbid_specifics,
        )

        # 素材缺授权是「可延后」的阻塞项，由第 7 步的素材闸门单独处理，
        # 语义上是 QUALITY_PASSED（文案合格、等素材），不是 FAILED（文案本身不合格）。
        # 因此这里把素材类错误从致命错误中剥离。
        deferrable = {"MEDIA_NOT_READY", "MEDIA_REQUIRED_MISSING"}
        fatal_errors = [i for i in validation.errors if i.code not in deferrable]
        outcome.validation_errors = [f"{i.code}: {i.message}" for i in fatal_errors]
        outcome.error_codes = [i.code for i in fatal_errors]
        outcome.validation_warnings = [f"{i.code}: {i.message}" for i in validation.warnings]

        fingerprint = content_fingerprint(content_type, draft.text_for_review())
        outcome.content_fingerprint = fingerprint

        asset_ids = list(asset_link_ids)
        if readiness is not None:
            asset_ids += [a.asset_id for a in readiness.candidates]
            outcome.media_ready = readiness.has_candidate
        outcome.asset_ids = asset_ids

        # --- 4.5) V3.2 审核（9 个检查器 + 评分 + 自动修改 + 独立复审 + 审计）---
        review_outcome = None
        review_summary: Dict[str, Any] = {"status": "NOT_RUN"}
        if self.review is not None:
            review_outcome = self._run_review(
                input_revision_id=source_revision.revision_id,
                **({"budget_revision": source_revision} if self.task_budget is not None else {}),
                task_id=task_id, content_type=content_type, draft=draft,
                topic=topic, gen_meta=gen_meta, readiness=readiness,
                requires_media=requires_media,
                publish_asset_ids=publish_asset_ids,
                history_fingerprints=history_fingerprints,
            )
            if review_outcome is None:
                outcome.stage = "review"
                outcome.reason = "已启用审核器但未得到审核结果，禁止推进"
                outcome.error_codes = ["REVIEW_RESULT_MISSING"]
                outcome.review = {"status": "ERROR", "completed": False}
                try:
                    self.queue.update_status(task_id, BLOCKED, error=outcome.reason,
                                             payload={"review": {"status": "ERROR", "completed": False},
                                                      "generation": gen_meta}, content_type=content_type)
                    outcome.final_status = BLOCKED
                except InvalidTransitionError as exc:
                    outcome.reason += f"（状态推进失败：{exc}）"
                return outcome
            if review_outcome is not None:
                review_summary = {
                    "status": "DONE",
                    "history_count": len(history_fingerprints),
                    "history_truncated": history_truncated,
                    "decision": review_outcome.record.final_decision,
                    "score": (review_outcome.score.total
                              if review_outcome.score else 0.0),
                    "band": (review_outcome.score.band
                             if review_outcome.score else ""),
                    "version": review_outcome.version,
                    "sha256": review_outcome.sha256,
                    "audit_path": review_outcome.audit_path,
                    # V4.2-A.4 / N-2：payload 里存**完整**拦截原因。
                    # 旧实现 ``blocking_reasons[:8]`` 会把第 9 条之后的原因
                    # 永久留在审计文件里、却进不了可被程序读取的结构，
                    # 事后按 payload 排查时就会得出"只有 8 条问题"的错误结论。
                    "blocking": list(review_outcome.record.blocking_reasons),
                    "blocking_total": len(
                        review_outcome.record.blocking_reasons),
                    "completed": review_outcome.record.completed,
                }
                outcome.review = review_summary
                # 自动修改过 → 用新版内容落库，并重算指纹
                if review_outcome.draft is not None and \
                        review_outcome.sha256 and \
                        review_outcome.sha256 != fingerprint.replace("c:", ""):
                    draft = review_outcome.draft
                    fingerprint = content_fingerprint(
                        content_type, draft.text_for_review())
                    outcome.title = draft.title or outcome.title
                    outcome.content_fingerprint = fingerprint

        # 选题资质：始终记录；真实发布路径在进入 READY 前失败关闭。
        try:
            from content_quality.topic_qualification import evaluate_collected as _qual_eval
            from content_quality.topic_qualification import is_publish_mode as _is_pub
            _mode = str(getattr(getattr(self.config, "app", None), "mode", "dry_run") or "dry_run")
            # 只看标题和采集原文；模型生成稿（标题/正文/标签）不参与资质判定。
            _qv = _qual_eval(topic, publish_mode=_is_pub(_mode))
            qual_meta = _qv.to_dict()
            qual_meta["publish_mode"] = _is_pub(_mode)
        except Exception as exc:  # noqa: BLE001
            qual_meta = {
                "eligible_for_real_publish": False,
                "code": "TOPIC_QUAL_UNPARSABLE",
                "reason": f"选题资质闸门不可用，失败关闭：{exc}",
                "publish_mode": mode != "dry_run",
            }

        content_payload = {
            "content": draft.to_dict(),
            "generation": gen_meta,
            "content_fingerprint": fingerprint,
            "asset_ids": asset_ids,
            "media_readiness": readiness.to_dict() if readiness else None,
            "review": review_summary,
            "article_art": article_art_meta,
            "topic_qualification": qual_meta,
            "fact_check": {
                "ok": not any(i.code.startswith(("UNVERIFIED", "SOURCE", "FORBIDDEN", "FACT_"))
                              for i in validation.errors),
                "errors": outcome.validation_errors,
            },
        }

        # --- 4.6) V4.1.3 官方证据关联 ---
        # 每个体裁各自留一条关联记录：它们共用同一批 official_notices（同一 event_id），
        # 但 content_fingerprint 不同。这样"文章/图片/视频继承同一事件证据"是可查证的。
        try:
            from ..queue import evidence as evidence_store
            verdict = evidence_store.verify(
                self.queue, draft.text_for_review(),
                task_id=task_id, content_type=content_type, record=True)
            content_payload["official_evidence"] = {
                "result": verdict.get("result"),
                "event_id": verdict.get("event_id"),
                "verified": verdict.get("verified"),
                "content_fingerprint": verdict.get("content_fingerprint"),
            }
        except Exception:      # pragma: no cover - 证据记录失败不影响主流程
            logger.exception("记录官方证据关联失败 task=%s", task_id)

        # --- 5) SELECTED → CONTENT_GENERATED ---
        try:
            # content_type 一并落库：采集阶段入队的任务还没有体裁，
            # 到这里才知道，不写就让「按体裁统计」全部归零。
            saved = self.queue.update_status(
                task_id, CONTENT_GENERATED, payload=content_payload,
                content_type=content_type,
                **({"expected_revision": source_revision} if source_revision is not None else {}),
            )
            if review_outcome is not None and review_outcome.releases:
                from content_quality.task_review_binding import bind_review
                bind_review(self.review.recorder, self.queue, source_revision,
                            saved.committed_revision, review_outcome)
        except InvalidTransitionError as exc:
            outcome.stage = "content_generated"
            outcome.reason = f"状态推进被拒绝：{exc}"
            return outcome

        except Exception:
            logger.exception("任务版本与审核绑定失败 task=%s", task_id)
            outcome.stage = "revision"
            outcome.reason = "任务版本已变化或审核绑定失败，禁止推进"
            outcome.error_codes = ["REVIEW_REVISION_UNVERIFIED"]
            return outcome

        # --- 5.5) V3.2 审核闸门：没通过就不许继续 ---
        if review_outcome is not None and not review_outcome.releases:
            from content_quality.models import (
                DECISION_BLOCKED,
                DECISION_FAIL_CLOSED,
                DECISION_NEEDS_HUMAN,
                DECISION_REJECT,
                DECISION_REVISE,
            )
            from ..queue import BLOCKED as Q_BLOCKED, NEEDS_HUMAN as Q_HUMAN
            from ..queue import FAIL_CLOSED as Q_FAIL_CLOSED
            from ..queue import REJECTED as Q_REJECTED

            decision = review_outcome.record.final_decision
            # V4.2-A.4 / N-2：写入任务的 error 字段时同样保留**全部**原因。
            # 这条字符串是运维唯一能看到"为什么被淘汰"的地方，截断等于丢证据。
            all_blocking = list(review_outcome.record.blocking_reasons)
            reason = "；".join(all_blocking) or "审核未通过"
            outcome.stage = "review"
            outcome.ok = False
            outcome.reason = f"审核未通过（{decision}）：{reason}"
            codes = {f.code for r in review_outcome.checks.values()
                     for f in r.findings if f.blocks_release}
            outcome.error_codes = sorted(codes) or ["REVIEW_NOT_PASSED"]
            # V4.0：不确定即淘汰。FAIL_CLOSED 与未知决策一律落到 FAIL_CLOSED 状态，
            # 不再默认转人工（NEEDS_HUMAN 仅保留兼容历史数据）。
            target = {
                DECISION_REJECT: Q_REJECTED,
                DECISION_NEEDS_HUMAN: Q_HUMAN,
                DECISION_BLOCKED: Q_BLOCKED,
                DECISION_REVISE: Q_FAIL_CLOSED,
                DECISION_FAIL_CLOSED: Q_FAIL_CLOSED,
            }.get(decision, Q_FAIL_CLOSED)
            try:
                self.queue.update_status(
                    task_id, target, error=outcome.reason,
                    payload={"review": review_summary},
                    content_type=content_type)
                outcome.final_status = target
            except InvalidTransitionError as exc:
                outcome.reason += f"（状态推进失败：{exc}）"
            return outcome

        # --- 6) 质量闸门 ---
        if fatal_errors:
            outcome.stage = "validate"
            outcome.reason = "校验未通过：" + "；".join(outcome.validation_errors)
            outcome.final_status = FAILED
            self.queue.update_status(
                task_id, FAILED, error=outcome.reason,
                payload={"validation": validation.to_dict(),
                         # quality_check 存**致命**错误码（已剔除可延后的素材类），
                         # 日报按这里聚合，才能与单次报告的「内容质量拦截」对齐
                         "quality_check": {"ok": False,
                                           "errors": outcome.validation_errors,
                                           "error_codes": list(outcome.error_codes)}},
                content_type=content_type,
            )
            return outcome

        media_ok = bool(readiness and readiness.has_candidate) if requires_media else True
        if requires_media and readiness is None:
            media_block_reason = (
                f"{content_type} 必须有「权益检查通过」的素材才能进入 READY，"
                "但该任务没有 trend_id（或未登记任何素材），无法完成素材授权核验"
            )
        elif requires_media:
            media_block_reason = (
                f"{content_type} 需要「权益检查通过」的素材才能进入 READY；"
                "当前素材授权状态为 unknown，已按规则拦截（仅登记来源，不下载、不发布）"
            )
        else:
            media_block_reason = ""

        video_extra = {}
        if content_type == "video":
            # 文案与基本素材候选不等于已经生成、审核过的成片。
            media_ok = False
            outcome.media_ready = False
            media_block_reason = "视频成片未制作并通过最终审核"
            try:
                from content_quality.models import compute_content_hash
                from ..media.video_order import make_video_order
                order = make_video_order(
                    task_id, str(topic.get("trend_id") or ""), draft.to_dict(),
                    review_summary, readiness.candidates if readiness is not None else [],
                    review_hash=compute_content_hash(draft),
                )
                video_extra = {"video_work_order": order,
                               "video_render": {"status": "NOT_RENDERED", "publish_authorized": False}}
            except Exception as exc:
                logger.warning("视频工单未生成 task=%s: %s", task_id, exc)
                video_extra = {"video_work_order": None,
                               "video_render": {"status": "BLOCKED", "publish_authorized": False,
                                                "reason": str(exc)}}
        self.queue.update_status(
            task_id, QUALITY_PASSED,
            payload={**video_extra, "validation": validation.to_dict(),
                     "quality_check": {"ok": True,
                                       "warnings": outcome.validation_warnings,
                                       "error_codes": []},
                     # 必须如实反映：需要素材但拿不出合格素材时，这里要是 False，
                     # 不能因为「没 trend_id 所以没查」就写成 ok=true。
                     "rights_check": {"ok": media_ok,
                                      "required": requires_media,
                                      "trend_id": str(topic.get("trend_id") or ""),
                                      "readiness_checked": readiness is not None,
                                      "reason": media_block_reason}},
        )

        # --- 7) 素材闸门 → READY ---
        if content_type == "video":
            # 独立受控制作入口不晋级队列；未来接入成片审核及恢复后才允许 READY。
            outcome.stage = "video_production"
            outcome.final_status = QUALITY_PASSED
            outcome.ok = False
            outcome.reason = media_block_reason
            outcome.error_codes = ["VIDEO_RENDER_PENDING"]
            return outcome
        if requires_media and not media_ok:
            outcome.stage = "media"
            outcome.final_status = QUALITY_PASSED
            outcome.ok = False
            outcome.reason = media_block_reason
            return outcome

        # 选题资质闸门：真实发布路径上，受限或无法判定的选题不得进入 READY。
        # dry_run 只记录判定、不在此处中断（既有测试契约不变，真实发布由放行闸门关闭）。
        _q_pub = bool(qual_meta and qual_meta.get("publish_mode"))
        _q_ok = bool(qual_meta and qual_meta.get("eligible_for_real_publish"))
        if _q_pub and not _q_ok:
            outcome.stage = "topic_qualification"
            outcome.ok = False
            outcome.final_status = QUALITY_PASSED
            outcome.reason = (qual_meta or {}).get("reason") or (
                "选题资质闸门失败关闭：不得进入自动真实发布"
            )
            outcome.error_codes = [(qual_meta or {}).get("code") or "TOPIC_QUAL_UNPARSABLE"]
            return outcome

        self.queue.update_status(task_id, READY, payload={"ready_at": now_iso(self.timezone)})
        outcome.stage = "ready"
        outcome.ok = True
        outcome.final_status = READY
        outcome.reason = "已进入发布候选（dry_run，未发布）"
        return outcome

    # ------------------------------------------------------------------
    def run_batch(
        self,
        *,
        content_types: Optional[Sequence[str]] = None,
        per_type: int = 1,
        eligible_only: bool = False,
        max_attempts: Optional[int] = None,
        deficits: Optional[Dict[str, int]] = None,
        active: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """按体裁批量推进。默认每类 1 条，便于小样本验证。"""
        types = list(content_types or CONTENT_TYPES)
        started = now_iso(self.timezone)
        outcomes: List[PipelineOutcome] = []

        if type(per_type) is not int or per_type < 1:
            raise ValueError("per_type must be positive")
        skipped: Dict[str, int] = {}
        if max_attempts is not None and (type(max_attempts) is not int or max_attempts < 0):
            raise ValueError("invalid batch limit")
        remaining = per_type * len(types) if max_attempts is None else max_attempts
        by_type = dict(deficits) if deficits is not None else None
        pool_size = min(remaining, per_type * len(types))
        pool = eligible_pool(self.queue, pool_size, skipped) if eligible_only and pool_size else []
        stopped = False
        for content_type in types:
            if not remaining or stopped:
                break
            count = min(per_type, remaining)
            if by_type is not None:
                count = min(count, by_type.get(content_type, 0))
            if count <= 0:
                continue
            if eligible_only:
                candidates, pool = pool[:count], pool[count:]
            else:
                candidates = self.queue.list_tasks(status=COLLECTED, limit=count)
                if not candidates:
                    candidates = self.queue.list_tasks(status=SELECTED, limit=count)
            for task in candidates[:count]:
                if active is not None and not active():
                    stopped = True
                    break
                remaining -= 1
                if by_type is not None:
                    by_type[content_type] -= 1
                try:
                    options = {"eligible_only": True} if eligible_only else {}
                    outcomes.append(self.run_for_task(task.task_id, content_type, **options))
                except Exception as exc:  # 单条失败不影响整批
                    logger.exception("流水线异常 task=%s", task.task_id)
                    outcomes.append(PipelineOutcome(
                        task_id=task.task_id, content_type=content_type,
                        ok=False, reason=f"未预期异常：{type(exc).__name__}: {exc}",
                        stage="exception",
                    ))

        report = {
            "started_at": started,
            "finished_at": now_iso(self.timezone),
            "content_types": types,
            "stopped": stopped,
            "total": len(outcomes),
            "qualification_skipped": skipped,
            "ok": sum(1 for o in outcomes if o.ok),
            "failed": sum(1 for o in outcomes if not o.ok),
            "by_status": {},
            "outcomes": [o.to_dict() for o in outcomes],
        }
        for o in outcomes:
            report["by_status"][o.final_status] = report["by_status"].get(o.final_status, 0) + 1
        return report


__all__ = ["ContentPipeline", "PipelineOutcome", "topic_from_task"]
