"""每日配额、持久化计数器与运行预算。

设计要点（对应阶段 3.5 需求第三、四节）：

* **配额与计数分离**：``DailyQuota`` 是"目标"，``DailyCounters`` 是"实际"，
  两者都由持久化记录（SQLite）推导，因此进程重启后不会重复计数或重复生成。
* **缺口驱动**：调度只为"缺口内容类型"挑选新热点，绝不为了凑够 5 条而重复使用
  同一份内容。
* **成本闸门**：``RunBudget`` 限制单次运行的模型调用次数，达到上限立即停止。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..queue import (
    COLLECTED,
    FAILED,
    PUBLISHED,
    QUALITY_PASSED,
    READY,
    RUNNING,
    SELECTED,
    TaskQueue,
    TopicReviewBlocked,
)
from ..queue import topic_review
from ..timeutil import now_iso, get_tz
from ..finance import _unique_object, _invalid_constant
from ..writer import ARTICLE, CONTENT_TYPES, MICRO_POST, VIDEO
from .production_stats import generation_day, local_ready_candidate, resolve_production_type, video_cohort

#: 认为"质量已通过"的状态集合（生成后仍在流程中的都算通过）
_QUALITY_OK_STATUSES = frozenset({QUALITY_PASSED, READY, RUNNING})


class SchedulerError(Exception):
    """调度错误。"""


# ======================================================================
# 配额（目标）
# ======================================================================
@dataclass
class DailyQuota:
    article: int = 2
    micro_post: int = 2
    video: int = 1
    daily_target: Optional[int] = None

    @property
    def total(self) -> int:
        return self.article + self.micro_post + self.video

    @property
    def generation_cap(self) -> int:
        """The configured total may tighten, never expand, the type targets."""
        return self.total if self.daily_target is None else min(self.total, self.daily_target)

    def as_dict(self) -> Dict[str, int]:
        return {"article": self.article, "micro_post": self.micro_post, "video": self.video,
                "total": self.total, "generation_cap": self.generation_cap}

    def for_type(self, content_type: str) -> int:
        return int(getattr(self, content_type, 0))

    @classmethod
    def from_config(cls, config: Any) -> "DailyQuota":
        lim = config.limits
        return cls(article=lim.article_target, micro_post=lim.micro_post_target,
                   video=lim.video_target, daily_target=getattr(lim, "daily_target", None))


@dataclass
class DailyPlan:
    date: str
    quota: DailyQuota
    assigned: Dict[str, List[str]] = field(default_factory=dict)
    missing: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "date": self.date,
            "quota": self.quota.as_dict(),
            "assigned": {k: len(v) for k, v in self.assigned.items()},
            "missing": dict(self.missing),
        }


def quota_from_config(config: Any) -> DailyQuota:
    """从配置读取每日配额。"""
    return DailyQuota.from_config(config)


def quota_mismatch_warning(config: Any) -> Optional[str]:
    """``limits.daily_target`` 与三类配额之和不一致时给出告警文本（可读，不抛错）。"""
    quota = DailyQuota.from_config(config)
    daily_target = int(getattr(config.limits, "daily_target", quota.total) or 0)
    if daily_target != quota.total:
        return (
            f"limits.daily_target={daily_target} 与 article+micro_post+video="
            f"{quota.total} 不一致；调度生成总量上限 {quota.generation_cap}，保留分项缺额，不自动扩量"
        )
    return None


def assign_content_types(quota: DailyQuota) -> List[str]:
    """按配额展开成内容类型序列。"""
    return [ARTICLE] * quota.article + [MICRO_POST] * quota.micro_post + [VIDEO] * quota.video


# ======================================================================
# 计数（实际，来自持久化记录）
# ======================================================================
@dataclass
class DailyCounters:
    """某个自然日（``YYYY-MM-DD``，按 ``app.timezone``）的实际产出计数。

    **统计口径**（每条都写明时间基准，避免"看起来矛盾"）：

    ==================== ============================================ ==========
    字段                  定义                                          时间基准
    ==================== ============================================ ==========
    collected_hotspots   当日新采集入库的热点任务数                      created_at
    model_calls          当日产生过的模型调用次数（每任务 1 次）        generated_at
    model_call_failed    其中模型调用本身失败（无可用文案）的条数        generated_at
    generated_total      当日**生成成功**的文案条数（模型返回可用内容）  generated_at
    quality_passed       当日生成且当前已过质量校验的条数                generated_at
    quality_blocked      当日生成但被校验拦成 FAILED 的条数（≠生成失败）  generated_at
    blocked_by_code      上述拦截按校验错误码聚合                       generated_at
    media_registered     当日新登记的素材份数                            created_at
    media_checked_ok     当日登记素材中文件校验通过且可用的份数          created_at
    media_rights_blocked 当日登记素材中授权不放行的份数                  created_at
    media_rights_pool    全库仍处授权不放行状态的素材份数（存量告警）    ——
    publish_candidates   当日生成且当前为 READY 的文章/微头条本地候选   generated_at
    publish_unknown      全库状态为 UNKNOWN、必须先核实的任务数          ——
    published_today      当日**真实发布成功**的条数                      published_at
    queue_snapshot       全库按状态的任务数（**非当日**，仅作总览）      ——
    ==================== ============================================ ==========

    为什么必须分开？
        上一轮日报把"生成失败"记成 0，而实际有 2 条任务 `FAILED`。原因是那 2 条
        **模型调用是成功的**（`generation.ok=true`），失败发生在**质量校验**环节。
        把两件事压在一个字段里，报表就必然说谎。所以：
        模型调用失败、文案生成失败、内容质量拦截、素材授权阻塞、可发布候选
        这五件事各有各的字段，互不顶替。
    """

    day: str
    quota: DailyQuota
    # ---- 采集（created_at）----
    collected_hotspots: int = 0
    collected_news: int = 0
    # ---- 生成（generated_at）----
    generated_by_type: Dict[str, int] = field(default_factory=dict)
    generated_total: int = 0
    model_calls: int = 0
    model_call_failed: int = 0
    generation_unverified: int = 0
    # ---- 质量（generated_at + 当前状态）----
    quality_passed: int = 0
    quality_blocked: int = 0
    blocked_by_code: Dict[str, int] = field(default_factory=dict)
    #: 按体裁拆分的"质量通过"与"可发布"，用于配额表逐行对照，避免只看总数
    quality_ok_by_type: Dict[str, int] = field(default_factory=dict)
    publishable_by_type: Dict[str, int] = field(default_factory=dict)
    # ---- 素材 ----
    media_registered: int = 0
    media_checked_ok: int = 0
    media_blocked: int = 0
    media_rights_pool: int = 0
    # ---- 发布 ----
    publish_candidates: int = 0
    publish_channel: str = "BLOCKED"
    publish_unknown: int = 0
    published_today: int = 0
    publish_daily_cap: int = 10
    # ---- 全库快照（非当日）----
    by_status: Dict[str, int] = field(default_factory=dict)
    video_production: Dict[str, Any] = field(default_factory=dict)

    # ---------------------------------------------------------- 缺口
    def generated(self, content_type: str) -> int:
        return int(self.generated_by_type.get(content_type, 0))

    def deficit(self, content_type: str) -> int:
        """该内容类型还差几条（不会为负）。"""
        return max(0, self.quota.for_type(content_type) - self.generated(content_type))

    def deficits(self) -> Dict[str, int]:
        return {t: self.deficit(t) for t in CONTENT_TYPES}

    @property
    def total_deficit(self) -> int:
        return sum(self.deficits().values())

    @property
    def quota_satisfied(self) -> bool:
        return self.total_deficit == 0

    @property
    def generation_admission_remaining(self) -> int:
        """Unknown current-day generation records conservatively occupy capacity."""
        return max(0, self.quota.generation_cap - self.generated_total - self.generation_unverified)

    @property
    def generation_failed(self) -> int:
        """兼容旧字段名：**仅指模型调用失败**，不含质量拦截。"""
        return self.model_call_failed

    @property
    def published(self) -> int:
        """兼容旧字段名：当日真实发布条数。"""
        return self.published_today

    @property
    def publish_cap_remaining(self) -> int:
        """当日还剩多少条真实发布额度（硬上限，全体裁共用）。"""
        return max(0, int(self.publish_daily_cap) - int(self.published_today))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "timezone": None,          # 由调用方填充
            "quota": self.quota.as_dict(),
            "collected_hotspots": self.collected_hotspots,
            "collected_news": self.collected_news,
            "generated": dict(self.generated_by_type),
            "generated_total": self.generated_total,
            "generation_cap": self.quota.generation_cap,
            "generation_admission_remaining": self.generation_admission_remaining,
            "model_calls": self.model_calls,
            "model_call_failed": self.model_call_failed,
            "generation_unverified": self.generation_unverified,
            "generation_failed": self.generation_failed,
            "quality_passed": self.quality_passed,
            "quality_blocked": self.quality_blocked,
            "blocked_by_code": dict(self.blocked_by_code),
            "quality_ok_by_type": dict(self.quality_ok_by_type),
            "publishable_by_type": dict(self.publishable_by_type),
            "media_registered": self.media_registered,
            "media_checked_ok": self.media_checked_ok,
            "media_blocked": self.media_blocked,
            "media_rights_pool": self.media_rights_pool,
            "publish_candidates": self.publish_candidates,
            "video_production": dict(self.video_production),
            "publish_channel": self.publish_channel,
            "publish_unknown": self.publish_unknown,
            "published": self.published_today,
            "published_today": self.published_today,
            "publish_daily_cap": self.publish_daily_cap,
            "publish_cap_remaining": self.publish_cap_remaining,
            "deficit": self.deficits(),
            "total_deficit": self.total_deficit,
            "quota_satisfied": self.quota_satisfied,
            "by_status": dict(self.by_status),
            "by_status_scope": "全库快照（非当日）",
            "definitions": DAILY_COUNTER_DEFINITIONS,
        }


#: 供报告直接引用的口径说明（避免文档与实现各说一套）
DAILY_COUNTER_DEFINITIONS: Dict[str, str] = {
    "collected_hotspots": "当日新采集入库的热榜任务数（task_type=hotspot，created_at=当日）",
    "collected_news": "当日新采集入库的新闻任务数（task_type=news，created_at=当日）",
    "model_calls": "当日产生过的模型调用次数，每任务 1 次（generation.generated_at=当日）",
    "model_call_failed": "模型调用本身失败、拿不到可用文案的条数（generation.ok=false）",
    "generated_total": "当日生成成功记录（generation.ok 为布尔 true 且体裁明确）",
    "generation_unverified": "当日生成标志或体裁不明确，或记录损坏且不能排除当日生成；不计入成功或明确失败，不等于全库异常数",
    "quality_passed": "当日生成且当前状态属于 QUALITY_PASSED/READY/RUNNING 的条数",
    "quality_blocked": "当日生成但被质量校验拦成 FAILED 的条数（模型本身是成功的）",
    "media_rights_blocked": "当日登记素材中授权不放行的份数",
    "publish_candidates": "当日生成且当前状态为 READY、体裁明确为文章或微头条的本地候选；不含尚无成片终审机制的视频，不代表真实发布授权",
    "video_production": "当日生成成功的视频文案队列当前进度；回执仅核对台账元数据，不重验文件及授权，非当日成片产量或终审通过数",
    "published_today": "当日真实发布成功的条数（以 payload.publish.published_at 为准）",
    "publish_daily_cap": "每日真实发布硬上限（全体裁共用，默认 10）",
    "queue_snapshot": "全库任务状态快照，不按日期过滤，仅用于总览",
}


def _content_type_of(task: Any, payload: Dict[str, Any]) -> str:
    return resolve_production_type(task, payload)


def publish_daily_cap_from_config(config: Any, *, default: int = 10) -> int:
    """每日真实发布硬上限（全体裁共用）。配置缺失时用 10。"""
    lim = getattr(config, "limits", None)
    raw = getattr(lim, "publish_daily_cap", None) if lim is not None else None
    try:
        cap = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return cap if cap >= 0 else default


def compute_daily_counters(
    queue: TaskQueue,
    quota: DailyQuota,
    *,
    day: str,
    media_registry: Any = None,
    publish_channel: str = "BLOCKED",
    publish_daily_cap: int = 10,
) -> DailyCounters:
    """从 SQLite 推导某个自然日的实际计数。

    **完全基于持久化记录**，因此进程重启后结果不变，不会重复计数。
    每个字段都能用一条独立 SQL 复现（见 ``DAILY_COUNTER_DEFINITIONS``），
    不允许出现"报告里有、库里查不到"的数字。
    """
    counters = DailyCounters(day=day, quota=quota, publish_channel=publish_channel,
                             publish_daily_cap=int(publish_daily_cap))
    counters.by_status = queue.count_by_status()

    # 1) 热榜和新闻分别计数。保留已有热点字段的语义，不把新闻重复计入。
    rows = queue.conn.execute(
        "SELECT task_type, COUNT(*) c FROM tasks WHERE task_type IN ('hotspot', 'news') "
        "AND substr(created_at, 1, 10) = ? GROUP BY task_type",
        (day,),
    ).fetchall()
    collected = {row["task_type"]: int(row["c"]) for row in rows}
    counters.collected_hotspots = collected.get("hotspot", 0)
    counters.collected_news = collected.get("news", 0)

    # 2) 逐个分析当日产生的 generation 记录（原文案配额和缺口口径保持不变）
    tz = get_tz(getattr(queue, "timezone", None))
    # Include invalid JSON and escaped field names. Decode strictly before counting.
    rows = queue.conn.execute(
        "SELECT * FROM tasks WHERE CASE WHEN json_valid(payload_json) "
        "THEN json_type(payload_json, '$.generation') IS NOT NULL ELSE 1 END"
    ).fetchall()
    for r in rows:
        try:
            payload = json.loads(r["payload_json"], object_pairs_hook=_unique_object,
                                 parse_constant=_invalid_constant)
            gen = payload.get("generation") if isinstance(payload, dict) else None
        except (TypeError, ValueError, RecursionError):
            gen = None
        recorded = generation_day(gen.get("generated_at"), tz) if isinstance(gen, dict) else None
        if recorded is None:
            # Only reserve capacity for potentially current records. Never infer a call.
            field = "updated_at" if "updated_at" in r.keys() else "created_at"
            last_day = generation_day(r[field], tz)
            if last_day is None or last_day >= day:
                counters.generation_unverified += 1
            continue
        if recorded != day:
            continue

        # 有 generation 记录 = 发生过一次模型调用
        counters.model_calls += 1
        if gen.get("ok") is False:
            # 只有明确的布尔失败才计为模型调用失败。
            counters.model_call_failed += 1
            continue
        if gen.get("ok") is not True:
            counters.generation_unverified += 1
            continue

        content_type = _content_type_of(r, payload)
        if not content_type:
            # 不明或冲突的体裁不计作成功产出，也不冒充模型失败。
            counters.generation_unverified += 1
            continue
        counters.generated_by_type[content_type] = (
            counters.generated_by_type.get(content_type, 0) + 1
        )
        counters.generated_total += 1

        status = str(r["status"])
        if status in _QUALITY_OK_STATUSES:
            counters.quality_passed += 1
            if content_type:
                counters.quality_ok_by_type[content_type] = (
                    counters.quality_ok_by_type.get(content_type, 0) + 1)
        elif status == FAILED:
            # 关键区分：模型成功了，是校验把它拦下的
            counters.quality_blocked += 1
            # 只聚合**致命**错误码（pipeline 写入的 quality_check.error_codes）。
            # 不能直接用 validation.errors —— 那里面还含可延后的素材类错误，
            # 会造成「日报口径」与「单次报告口径」不一致。
            qc = payload.get("quality_check") or {}
            codes = qc.get("error_codes")
            if codes is None:
                # 老数据没有结构化码时，退化到从字符串前缀里取，保证可读
                codes = [str(e).split(":", 1)[0].strip()
                         for e in (qc.get("errors") or []) if e]
            for code in codes:
                if code:
                    counters.blocked_by_code[code] = (
                        counters.blocked_by_code.get(code, 0) + 1
                    )
        if local_ready_candidate(r, payload):
            candidate_type = resolve_production_type(r, payload)
            counters.publish_candidates += 1
            counters.publishable_by_type[candidate_type] = (
                counters.publishable_by_type.get(candidate_type, 0) + 1)
    counters.video_production = video_cohort(rows, day, tz)

    # 3) 素材：当日登记口径 + 全库存量口径（两者含义不同，不能混用）
    if media_registry is not None:
        for asset in media_registry.list_created_on(day):
            counters.media_registered += 1
            if asset.verification_status in ("VERIFIED", "DEFERRED") and asset.file_present:
                counters.media_checked_ok += 1
            if not asset.rights_allowed:
                counters.media_blocked += 1
        counters.media_rights_pool = int(media_registry.count_rights_blocked())

    # 4) 全库待核实任务（安全告警指标，不按日期过滤）
    row = queue.conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE status = 'UNKNOWN'"
    ).fetchone()
    counters.publish_unknown = int(row["c"]) if row else 0

    # 5) 当日真实发布：只认 payload.publish.published_at，绝不从本地状态推断
    counters.published_today = count_published_today(queue, day=day)

    return counters


#: 视为「真实发布成功」的 payload.publish.status 取值
PUBLISH_SUCCESS_STATUSES: Tuple[str, ...] = ("PUBLISHED", "DONE", "OK")


def _scan_publish_receipts(
    queue: TaskQueue, *, day: Optional[str] = None
) -> List[Dict[str, str]]:
    """扫描全库的发布回执，返回 ``[{"task_id","content_type","published_at"}]``。

    唯一判据：任务 payload 里存在 ``publish.published_at``，且 ``publish.status``
    属于成功枚举。**绝不**用任务的 ``status`` 字段推断——``READY`` 只是本地可发，
    不等于已发布。``day`` 为 ``None`` 时统计全库（有史以来）。
    """
    rows = queue.conn.execute(
        "SELECT task_id, content_type, payload_json FROM tasks"
        " WHERE payload_json LIKE '%\"publish\"%'"
    ).fetchall()
    out: List[Dict[str, str]] = []
    for r in rows:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except (TypeError, ValueError):
            continue
        pub = (payload or {}).get("publish") or {}
        if not isinstance(pub, dict):
            continue
        published_at = str(pub.get("published_at") or "")
        if not published_at:
            continue
        if day is not None and published_at[:10] != day:
            continue
        if str(pub.get("status") or "").upper() not in PUBLISH_SUCCESS_STATUSES:
            continue
        out.append({
            "task_id": str(r["task_id"]),
            "content_type": str(r["content_type"] or ""),
            "published_at": published_at,
        })
    return out


def count_published_today(queue: TaskQueue, *, day: str) -> int:
    """当日真实发布成功的条数。

    只统计 ``payload.publish.published_at`` 前缀为当日的任务——这是发布器在拿到
    **平台侧可核验结果**后写入的字段。没有该字段就是 0，不用 ``status`` 推断。
    """
    return len(_scan_publish_receipts(queue, day=day))


def published_counts_by_type(
    queue: TaskQueue, *, day: Optional[str] = None
) -> Dict[str, int]:
    """按体裁统计真实发布条数。``day=None`` 统计全库，给定日期则只算当日。

    与 :func:`count_published_today` 共用同一套判据，避免两处口径打架。
    """
    counts: Dict[str, int] = {}
    for rec in _scan_publish_receipts(queue, day=day):
        ct = rec["content_type"] or "unknown"
        counts[ct] = counts.get(ct, 0) + 1
    return counts


# ======================================================================
# 运行预算（成本闸门）
# ======================================================================
@dataclass
class RunBudget:
    """单次运行的模型调用预算。``max_model_calls<=0`` 表示完全不允许调用模型。"""

    max_model_calls: int = 5
    used: int = 0

    @property
    def remaining(self) -> int:
        return max(0, int(self.max_model_calls) - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= int(self.max_model_calls)

    def allow(self, n: int = 1) -> bool:
        """是否还允许再调用 ``n`` 次（不消耗预算）。"""
        return self.used + n <= int(self.max_model_calls)

    def consume(self, n: int = 1) -> bool:
        """消耗预算；不足则返回 ``False`` 且不改变计数。"""
        if not self.allow(n):
            return False
        self.used += n
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {"max_model_calls": self.max_model_calls, "used": self.used,
                "remaining": self.remaining, "exhausted": self.exhausted}


# ======================================================================
# 兼容阶段 2 的「挑选 + 标记」计划（保留原语义）
# ======================================================================
def build_daily_plan(queue: TaskQueue, quota: DailyQuota, *, timezone: str = "Asia/Shanghai") -> DailyPlan:
    """把队列中 COLLECTED 状态的任务标记为 SELECTED，并按配额分配内容类型。

    注意：本函数只做「挑选 + 标记」，不生成文案、不发布。
    （阶段 3.5 的调度默认走 :class:`~ttauto.scheduler.runner.DailyRunner`，
    本函数保留以兼容既有调用与测试。）
    """
    plan = DailyPlan(date=now_iso(timezone)[:10], quota=quota)
    wanted = assign_content_types(quota)

    candidates = queue.list_tasks(status=COLLECTED, limit=max(quota.total * 5, 50),
                                  order="created_at ASC")
    plan.assigned = {ARTICLE: [], MICRO_POST: [], VIDEO: []}
    plan.missing = {}

    idx = 0
    for content_type in wanted:
        if idx >= len(candidates):
            plan.missing[content_type] = plan.missing.get(content_type, 0) + 1
            continue
        task = candidates[idx]
        idx += 1
        # V4.1.2 / F-01：先审后选，审不过的任务不进入 SELECTED
        record = topic_review.ensure(queue, task)
        if not record.get("passed"):
            plan.missing[content_type] = plan.missing.get(content_type, 0) + 1
            continue
        try:
            queue.update_status(task.task_id, SELECTED,
                                payload={"content_type": content_type})
        except TopicReviewBlocked:      # pragma: no cover - update_status 内已有守卫
            plan.missing[content_type] = plan.missing.get(content_type, 0) + 1
            continue
        plan.assigned.setdefault(content_type, []).append(task.task_id)

    return plan


__all__ = [
    "SchedulerError", "DailyQuota", "DailyPlan", "DailyCounters", "RunBudget",
    "quota_from_config", "quota_mismatch_warning", "assign_content_types",
    "compute_daily_counters", "build_daily_plan",
    "count_published_today", "published_counts_by_type", "PUBLISH_SUCCESS_STATUSES",
]
