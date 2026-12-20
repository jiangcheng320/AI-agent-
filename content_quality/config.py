"""审核配置、阈值与**调用预算**。

为什么预算要单独一个类：
    §11 明确"单条内容最多 2 次常规审核调用、最多 2 轮自动修改、不得有隐藏重试"。
    如果只在调用点上写 ``if``，一旦有人加一个 ``retry=2`` 的循环就破了。
    所以预算必须是一个**记账对象**：每次调用前问 ``can_call()``，调用后 ``record()``，
    并且记录真实用途、模型、token、耗时、是否模拟 —— 少记一条就是隐藏重试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------- 用途
PURPOSE_REVIEW = "review"          # 独立复审 / 二次判读
PURPOSE_REVISION = "revision"      # 自动修改
PURPOSE_FACT = "fact"              # 事实核验辅助

_PURPOSE_LIMITS = {
    PURPOSE_REVIEW: 2,
    PURPOSE_REVISION: 2,
    PURPOSE_FACT: 2,
}


class BudgetExceeded(RuntimeError):
    """预算已用尽。**必须显式抛出，不许静默降级成"通过"。**"""


@dataclass
class ReviewBudget:
    """单条内容的审核侧模型调用预算。"""

    max_review_calls: int = 2
    max_revision_rounds: int = 2
    max_fact_calls: int = 2
    #: 兜底总闸门：任何用途加起来不得超过它
    total_cap: int = 6
    used: int = 0
    calls: List[Dict[str, Any]] = field(default_factory=list)
    by_purpose: Dict[str, int] = field(default_factory=dict)

    # ---- 查询 ----
    def limit_for(self, purpose: str) -> int:
        if purpose == PURPOSE_REVIEW:
            return self.max_review_calls
        if purpose == PURPOSE_REVISION:
            return self.max_revision_rounds
        if purpose == PURPOSE_FACT:
            return self.max_fact_calls
        return 0

    def used_for(self, purpose: str) -> int:
        return int(self.by_purpose.get(purpose, 0))

    def can_call(self, purpose: str) -> bool:
        if self.used >= self.total_cap:
            return False
        return self.used_for(purpose) < self.limit_for(purpose)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.total_cap

    # ---- 记账 ----
    def record(
        self,
        purpose: str,
        *,
        model: str = "",
        provider: str = "",
        tokens: int = 0,
        latency_ms: int = 0,
        ok: bool = True,
        simulated: bool = False,
        note: str = "",
    ) -> Dict[str, Any]:
        """记一次真实调用。返回该条记录，便于调用方原样塞进审核报告。"""
        entry = {
            "seq": self.used + 1,
            "purpose": purpose,
            "model": model,
            "provider": provider,
            "tokens": int(tokens),
            "latency_ms": int(latency_ms),
            "ok": bool(ok),
            "simulated": bool(simulated),
            "note": note,
        }
        self.used += 1
        self.by_purpose[purpose] = self.used_for(purpose) + 1
        self.calls.append(entry)
        return entry

    def reserve(self, purpose: str, **kwargs: Any) -> Dict[str, Any]:
        """:meth:`record` 的前置闸门版：超预算直接抛 :class:`BudgetExceeded`。

        **不要用"记一条 simulated"来绕过**：那正是"假装完成了第二模型审核"。
        """
        if not self.can_call(purpose):
            raise BudgetExceeded(
                f"审核预算已用尽：purpose={purpose} "
                f"已用 {self.used_for(purpose)}/{self.limit_for(purpose)}，"
                f"总用量 {self.used}/{self.total_cap}"
            )
        return self.record(purpose, **kwargs)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "used": self.used,
            "total_cap": self.total_cap,
            "by_purpose": dict(self.by_purpose),
            "limits": {
                PURPOSE_REVIEW: self.max_review_calls,
                PURPOSE_REVISION: self.max_revision_rounds,
                PURPOSE_FACT: self.max_fact_calls,
            },
            "calls": list(self.calls),
        }


# --------------------------------------------------------------------- 评分权重
#: §10 规定的 100 分制权重。**顺序即报告里的展示顺序。**
SCORE_WEIGHTS: Dict[str, int] = {
    "fact": 25,          # 事实准确性与证据
    "value": 15,         # 信息价值与深度
    "originality": 15,   # 原创性与重复度
    "title": 10,         # 标题与正文一致性
    "structure": 10,     # 结构和可读性
    "compliance": 10,    # 合规及风险
    "media": 10,         # 素材质量和版权
    "genre": 5,          # 体裁适配
}

SCORE_LABELS: Dict[str, str] = {
    "fact": "事实准确性与证据",
    "value": "信息价值与深度",
    "originality": "原创性与重复度",
    "title": "标题与正文一致性",
    "structure": "结构和可读性",
    "compliance": "合规及风险",
    "media": "素材质量和版权",
    "genre": "体裁适配",
}

#: 分数带阈值（§10）
SCORE_PASS_MIN = 90
SCORE_REVISE_MIN = 80
SCORE_REWRITE_MIN = 70


@dataclass
class GenreLimits:
    """各体裁的长度/结构下限。默认值取自平台常识，可被配置覆盖。"""

    title_min: int = 8
    title_max: int = 30
    body_min: int = 120
    body_max: int = 4000
    paragraph_min: int = 1
    #: 视频脚本最短口播字数
    script_min: int = 80
    #: 微头条最短正文
    micro_body_min: int = 60


#: 各体裁默认限制
GENRE_LIMITS: Dict[str, GenreLimits] = {
    "article": GenreLimits(title_min=8, title_max=30, body_min=300, body_max=4000),
    #: D-069：article 体裁的 weitoutiao 输出格式。无标题，「标题」类检查改查首句导语，
    #: 首句可长于标题，故 title_max=60（只调长度阈值）；正文 300–800、2–4 段。
    "weitoutiao": GenreLimits(title_min=8, title_max=60, body_min=300, body_max=800,
                              paragraph_min=2),
    "micro_post": GenreLimits(title_min=4, title_max=40, body_min=60, body_max=800,
                              micro_body_min=60),
    "video": GenreLimits(title_min=6, title_max=25, body_min=80, body_max=2000,
                         script_min=80),
}


@dataclass
class ReviewConfig:
    """审核阈值总表。**每个字段都必须有消费点**（见 V32_ACCEPTANCE_REPORT）。"""

    # ---- 总开关 ----
    enabled: bool = True
    #: 网络取证（可达性 / 站外多源）。离线环境必须为 False；
    #: False 时在 publish 模式下会把 SOURCE_NETWORK_UNVERIFIED 升级为阻断（D-026）。
    network_verification: bool = False
    http_timeout_seconds: int = 8

    # ---- 选题 ----
    stale_news_days: int = 7            # 超过 N 天视为旧闻重炒（= publication 窗口）
    topic_min_title_len: int = 4
    #: ``collection_freshness`` 窗口：采集快照超过 N 天不得再被复用。
    #: 与 ``stale_news_days`` 是**两个不同语义**（V4.2 Phase 1-R）：
    #: 前者问"这篇新闻还新不新"，后者问"这份快照还能不能当证据"。
    #: 同一篇新闻可以"快照很新但内容很旧"，反之亦然。
    collection_max_age_days: int = 7
    #: 历史背景 / 知识科普类内容的 publication 窗口（这类内容不按日算时效）。
    background_max_age_days: int = 3650

    # ---- 事实 ----
    #: 未核验的具体数字：warning 还是 blocking
    unverified_number_is_blocking: bool = True
    #: 允许的"概括表述"白名单（出现这些词不算编造数字）
    allow_approximate_wording: bool = True

    # ---- 原创性 ----
    similarity_fail: float = 0.85       # 与来源/历史的相似度硬线
    similarity_warn: float = 0.60
    #: 与近 N 天已发布内容的重复判定窗口
    duplicate_window_days: int = 30

    # ---- 标题 ----
    title_clickbait_block: bool = True
    title_max_exclamation: int = 1

    # ---- 合规 ----
    #: 高风险领域默认转人工（§8），模型不得自我放行
    high_risk_requires_human: bool = True
    #: AI 生成内容必须标注
    require_ai_label: bool = True

    # ---- 素材 ----
    image_min_width: int = 640
    image_min_height: int = 360
    video_min_seconds: float = 3.0
    video_max_seconds: float = 600.0
    video_min_width: int = 540
    video_min_height: int = 960

    # ---- 预算 ----
    max_review_calls: int = 2
    max_revision_rounds: int = 2
    max_fact_calls: int = 2
    total_call_cap: int = 6

    #: 何时要求第二模型独立复审：
    #:   never | high_risk（默认）| high_risk_or_low_score | always
    #: 默认只在高风险领域强制，避免把每条普通内容都卡在"第二个模型"上；
    #: 但一旦要求就必须真的完成，不可用即拦截（§11）。
    second_review_policy: str = "high_risk"

    # ---- 体裁限制 ----
    genre_limits: Dict[str, GenreLimits] = field(
        default_factory=lambda: dict(GENRE_LIMITS))

    #: 通过分数线。§10 规定 90 分起算，**只允许收紧（90–100），不允许放宽**。
    #: 放宽等于为了通过率降低标准，§18 明令禁止。
    #: 早先这个键只存在于 config.yaml 而没有消费点，属于"写了不生效"的哑配置。
    score_pass_min: int = SCORE_PASS_MIN

    def __post_init__(self) -> None:
        self.score_pass_min = int(self.score_pass_min)
        if not (SCORE_PASS_MIN <= self.score_pass_min <= 100):
            raise ValueError(
                f"score_pass_min 必须在 {SCORE_PASS_MIN}–100 之间，"
                f"收到 {self.score_pass_min}：§10 规定 90 分及格，只允许收紧不允许放宽")
        if self.second_review_policy not in ("never", "high_risk",
                                             "high_risk_or_low_score", "always"):
            raise ValueError(
                f"未知 second_review_policy：{self.second_review_policy!r}")

    def limits_for(self, content_type: str) -> GenreLimits:
        return self.genre_limits.get(content_type) or GenreLimits()

    def new_budget(self) -> ReviewBudget:
        return ReviewBudget(
            max_review_calls=self.max_review_calls,
            max_revision_rounds=self.max_revision_rounds,
            max_fact_calls=self.max_fact_calls,
            total_cap=self.total_call_cap,
        )


__all__ = [
    "PURPOSE_REVIEW", "PURPOSE_REVISION", "PURPOSE_FACT",
    "ReviewBudget", "BudgetExceeded",
    "SCORE_WEIGHTS", "SCORE_LABELS",
    "SCORE_PASS_MIN", "SCORE_REVISE_MIN", "SCORE_REWRITE_MIN",
    "GenreLimits", "GENRE_LIMITS", "ReviewConfig",
]
