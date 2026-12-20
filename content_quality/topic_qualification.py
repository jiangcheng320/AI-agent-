"""选题资质闸门：不申请新闻许可，收紧选题；失败关闭。

用户拍板（项目负责人转达）：
- 不申请新闻许可。时政、经济（含「秋收进度」这类），以及没有专业资质的
  健康、财经内容，不得进入自动真实发布。
- 体育、生活等可以继续。
- 失败关闭，不放宽断言。类别无法判定时，真实发布路径一律关闭。

本模块只做判定，不改授权标记，不改生产配置。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---- 类别与失败关闭码 ----
CAT_POLITICS = "politics"
CAT_ECONOMY = "economy"
CAT_HEALTH = "health"
CAT_FINANCE = "finance"
CAT_SPORTS = "sports"
CAT_LIFESTYLE = "lifestyle"
CAT_ENTERTAINMENT = "entertainment"
CAT_UNKNOWN = "unknown"

RESTRICTED = frozenset({CAT_POLITICS, CAT_ECONOMY, CAT_HEALTH, CAT_FINANCE})
ALLOWED = frozenset({CAT_SPORTS, CAT_LIFESTYLE, CAT_ENTERTAINMENT})

TOPIC_QUAL_POLITICS = "TOPIC_QUAL_POLITICS"
TOPIC_QUAL_ECONOMY = "TOPIC_QUAL_ECONOMY"
TOPIC_QUAL_HEALTH = "TOPIC_QUAL_HEALTH"
TOPIC_QUAL_FINANCE = "TOPIC_QUAL_FINANCE"
TOPIC_QUAL_UNPARSABLE = "TOPIC_QUAL_UNPARSABLE"

_CODE_BY_CAT = {
    CAT_POLITICS: TOPIC_QUAL_POLITICS,
    CAT_ECONOMY: TOPIC_QUAL_ECONOMY,
    CAT_HEALTH: TOPIC_QUAL_HEALTH,
    CAT_FINANCE: TOPIC_QUAL_FINANCE,
    CAT_UNKNOWN: TOPIC_QUAL_UNPARSABLE,
}

# 受限词：先匹配受限类（与允许类冲突时以受限为准，不得被「体育经济」这类标题放过）。
# 词表只用于收紧选题，不用于放行未列出的敏感领域。
_RESTRICTED_TERMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (CAT_POLITICS, (
        "时政", "政治", "党政", "中央政治局", "国务院", "人大常委会",
        "外交部", "国防部", "领导人", "主席会见", "总理", "外长",
        "军事演习", "军事冲突", "战争", "军演", "领土争端",
        "选举投票", "政党", "政策发布", "政务", "官宣政策",
        "两会", "政协", "纪委", "巡视组",
    )),
    (CAT_ECONOMY, (
        "秋收进度", "夏收进度", "春耕进度", "粮食产量", "粮食库存",
        "宏观经济", "经济数据", "gdp", "CPI", "ppi", "通胀",
        "失业率", "社融", "央行", "降准", "降息", "汇率中间价",
        "经济形势", "经济下行", "经济复苏", "经济普查",
        "产业政策", "财政支出", "财政赤字",
    )),
    (CAT_HEALTH, (
        "疾病治疗", "用药建议", "处方药", "疫苗接种", "癌症治疗",
        "诊断方法", "养生偏方", "医疗事故", "临床指南", "病情解读",
        "药品疗效", "手术方案", "健康诊断", "医学建议", "问诊",
        "传染病疫情", "流行病学",
        # 端到端演练补充（生活频道偏健康标题曾因模型标签「生活」被放行）：
        "医生", "感染", "症状", "医院", "用药", "中毒", "疾病",
        "风险降低", "风险可降低", "降低风险", "研究表明",
        "送医", "急救", "毒性", "患者",
    )),
    (CAT_FINANCE, (
        "股票推荐", "个股分析", "基金定投", "理财产品", "投资策略",
        "炒股", "荐股", "证券投资", "期货交易", "外汇投资",
        "内幕消息", "涨停板", "配资", "杠杆理财",
    )),
)

_ALLOWED_TERMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (CAT_SPORTS, (
        "体育", "足球", "篮球", "乒乓球", "羽毛球", "网球", "排球",
        "nba", "cba", "中超", "欧冠", "世界杯赛", "奥运会", "亚运会",
        "联赛", "锦标赛", "比分", "进球", "运动员", "教练换人",
        "马拉松", "游泳比赛", "田径",
        "夺冠", "国乒", "赛事", "决赛", "半决赛", "世锦赛", "公开赛",
        "球员", "球队", "金牌得主",
    )),
    (CAT_LIFESTYLE, (
        "生活", "美食", "家常菜", "食谱", "旅游攻略", "出行攻略",
        "穿搭", "家居", "宠物护理", "园艺", "周末去哪", "探店",
        "手账", "收纳", "装修灵感",
    )),
    (CAT_ENTERTAINMENT, (
        "娱乐", "影视", "综艺", "演唱会", "新歌", "追剧", "档期",
        "电影票房", "剧评", "音乐节",
    )),
)


@dataclass
class QualificationVerdict:
    category: str
    eligible_for_real_publish: bool
    code: str = ""
    reason: str = ""
    hits: List[str] = field(default_factory=list)
    text_sample: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category,
            "eligible_for_real_publish": self.eligible_for_real_publish,
            "code": self.code,
            "reason": self.reason,
            "hits": list(self.hits),
        }


def _text_of(topic: Any, title: str = "", body: str = "") -> str:
    parts: List[str] = [title or "", body or ""]
    if isinstance(topic, dict):
        for key in ("title", "original_title", "summary", "text", "topic",
                    "query", "category", "tag"):
            parts.append(str(topic.get(key) or ""))
        tags = topic.get("tags") or topic.get("keywords") or []
        if isinstance(tags, (list, tuple)):
            parts.extend(str(x) for x in tags)
        extra = topic.get("extra") or {}
        if isinstance(extra, dict):
            for key in ("title", "summary", "category", "word"):
                parts.append(str(extra.get(key) or ""))
    elif topic is not None:
        parts.append(str(topic))
    return "\n".join(p for p in parts if p)


def _find_hits(hay: str, terms: Sequence[str]) -> List[str]:
    low = hay.lower()
    hits = []
    for t in terms:
        if t.lower() in low:
            hits.append(t)
    return hits


def classify(topic: Any, title: str = "", body: str = "") -> QualificationVerdict:
    """判定选题类别。受限命中优先；无法判定则为 unknown。"""
    hay = _text_of(topic, title, body)
    sample = hay.replace("\n", " ").strip()[:160]
    if not sample:
        return QualificationVerdict(
            category=CAT_UNKNOWN,
            eligible_for_real_publish=False,
            code=TOPIC_QUAL_UNPARSABLE,
            reason="选题文本为空，无法判定类别，真实发布失败关闭",
            text_sample="",
        )
    for cat, terms in _RESTRICTED_TERMS:
        hits = _find_hits(hay, terms)
        if hits:
            code = _CODE_BY_CAT[cat]
            reasons = {
                CAT_POLITICS: "时政类选题：未申请新闻许可，不得进入自动真实发布",
                CAT_ECONOMY: "经济类选题（含秋收进度等）：未申请新闻许可，不得进入自动真实发布",
                CAT_HEALTH: "健康类选题：无专业资质，不得进入自动真实发布",
                CAT_FINANCE: "财经类选题：无专业资质，不得进入自动真实发布",
            }
            return QualificationVerdict(
                category=cat,
                eligible_for_real_publish=False,
                code=code,
                reason=reasons[cat] + f"（命中：{'、'.join(hits[:4])}）",
                hits=hits,
                text_sample=sample,
            )
    for cat, terms in _ALLOWED_TERMS:
        hits = _find_hits(hay, terms)
        if hits:
            return QualificationVerdict(
                category=cat,
                eligible_for_real_publish=True,
                reason=f"允许类别 {cat}（命中：{'、'.join(hits[:4])}）",
                hits=hits,
                text_sample=sample,
            )
    return QualificationVerdict(
        category=CAT_UNKNOWN,
        eligible_for_real_publish=False,
        code=TOPIC_QUAL_UNPARSABLE,
        reason="选题类别无法判定，真实发布按失败关闭处理",
        text_sample=sample,
    )


_EXTRA_COLLECTED_KEYS = ("title", "summary", "word")


def _collected_parts_from_topic(topic: Any) -> Tuple[str, List[str]]:
    """选题字典（``pipeline.topic_from_task`` 形状）→ (标题, 采集原文片段)。

    只取采集侧写入的字段：标题、``news.title`` / ``news.content``、
    ``extra`` 的 title/summary/word。**不读模型写的 tags/category/正文。**
    """
    if not isinstance(topic, dict):
        return (str(topic or "") if topic is not None else ""), []
    title = str(topic.get("title") or "")
    parts: List[str] = []
    news = topic.get("news") or {}
    if isinstance(news, dict):
        parts.append(str(news.get("title") or ""))
        parts.append(str(news.get("content") or ""))
    extra = topic.get("extra") or {}
    if isinstance(extra, dict):
        for key in _EXTRA_COLLECTED_KEYS:
            parts.append(str(extra.get(key) or ""))
    return title, [p for p in parts if p]


def collected_text_of_task(task: Any) -> Tuple[str, str]:
    """任务 → (标题, 采集原文)。

    资质判定只看标题和采集原文：任务标题、``payload.title``、
    ``payload.news.title`` / ``payload.news.content``、``payload.extra`` 的
    title/summary/word。``payload.content``（模型生成稿，含 tags）与
    ``payload.topic`` 一律不采信。
    """
    if task is None:
        return "", ""
    payload = getattr(task, "payload", None) or {}
    if not isinstance(payload, dict):
        payload = {}
    title = str(getattr(task, "title", "") or "") or str(payload.get("title") or "")
    view = {
        "title": title,
        "news": payload.get("news") or {},
        "extra": payload.get("extra") or {},
    }
    _t, parts = _collected_parts_from_topic(view)
    ptitle = str(payload.get("title") or "")
    if ptitle and ptitle != title:
        parts.insert(0, ptitle)
    return title, "\n".join(parts)


def classify_collected(topic: Any = None, *, task: Any = None) -> QualificationVerdict:
    """只用标题和采集原文判定类别（不采信模型标签/正文）。"""
    if task is not None:
        title, body = collected_text_of_task(task)
    else:
        title, parts = _collected_parts_from_topic(topic)
        body = "\n".join(parts)
    return classify(None, title=title, body=body)


def evaluate_collected(topic: Any = None, *, task: Any = None,
                       publish_mode: bool = False) -> QualificationVerdict:
    """``evaluate`` 的采集原文版本：判定口径同 ``classify_collected``。"""
    v = classify_collected(topic, task=task)
    if publish_mode and not v.eligible_for_real_publish:
        if not v.code:
            v.code = TOPIC_QUAL_UNPARSABLE
        if not v.reason:
            v.reason = "真实发布路径选题资质失败关闭"
    return v


def blocks_real_publish(verdict: QualificationVerdict) -> bool:
    return not verdict.eligible_for_real_publish


def is_publish_mode(ctx_or_mode: Any) -> bool:
    """真实发布路径：mode 为 publish / live / production，或 ctx.is_publish_mode。"""
    if ctx_or_mode is None:
        return False
    flag = getattr(ctx_or_mode, "is_publish_mode", None)
    if flag is not None:
        return bool(flag)
    mode = ctx_or_mode
    if not isinstance(mode, str):
        mode = str(getattr(ctx_or_mode, "mode", "")
                   or getattr(getattr(ctx_or_mode, "config", None), "app", None)
                   and getattr(ctx_or_mode.config.app, "mode", "")
                   or "")
    return str(mode).strip().lower() in {"publish", "live", "production", "real"}


def evaluate(
    topic: Any,
    *,
    title: str = "",
    body: str = "",
    publish_mode: bool = False,
) -> QualificationVerdict:
    """返回判定。dry_run 下同样给出类别；仅真实发布路径把 unknown/受限视为必须关闭。"""
    v = classify(topic, title=title, body=body)
    # 受限类在任何模式下都不得视为「可真实发布」。
    # unknown 在 dry_run 也标记为不可真实发布，但不由本函数单独中断 dry_run 流水。
    if publish_mode and not v.eligible_for_real_publish:
        if not v.code:
            v.code = TOPIC_QUAL_UNPARSABLE
        if not v.reason:
            v.reason = "真实发布路径选题资质失败关闭"
    return v


def gate_checks_for_task(task: Any, *, publish_mode: bool = True) -> List[Dict[str, Any]]:
    """给放行闸门用的额外检查项（真实发布必过）。

    只看任务标题和采集原文；模型生成稿（``payload.content``，含 tags）不参与判定，
    防止模型写一个「生活」标签就把健康稿翻成允许类。
    """
    v = evaluate_collected(task=task, publish_mode=publish_mode)
    ok = v.eligible_for_real_publish
    return [{
        "name": "topic_qualification",
        "ok": ok,
        "detail": v.reason if not ok else v.reason,
        "code": v.code,
        "category": v.category,
        "basis": "title+collected_source",
        "verdict": v.to_dict(),
    }]


__all__ = [
    "ALLOWED",
    "CAT_ECONOMY",
    "CAT_ENTERTAINMENT",
    "CAT_FINANCE",
    "CAT_HEALTH",
    "CAT_LIFESTYLE",
    "CAT_POLITICS",
    "CAT_SPORTS",
    "CAT_UNKNOWN",
    "QualificationVerdict",
    "RESTRICTED",
    "TOPIC_QUAL_ECONOMY",
    "TOPIC_QUAL_FINANCE",
    "TOPIC_QUAL_HEALTH",
    "TOPIC_QUAL_POLITICS",
    "TOPIC_QUAL_UNPARSABLE",
    "blocks_real_publish",
    "classify",
    "classify_collected",
    "collected_text_of_task",
    "evaluate",
    "evaluate_collected",
    "gate_checks_for_task",
    "is_publish_mode",
]
