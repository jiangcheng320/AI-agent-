"""§4 事实核验：按 **claim 级** 核验，不是"整篇看起来没问题"。

这个模块的设计只有一个目的：**让"编造"这件事在结构上留下痕迹。**

三条最容易造假的路径，分别对应三道闸：
    1. 编数字（含"把 13884467 写成 1300 万"）→ 数字必须能在证据里**原样**找到；
    2. 编引语/编来源（"记者了解到""据 XX 报道"）→ 引语必须能在证据里找到原文；
    3. 把推测写成事实（"这意味着""显然"）→ 触发 ``CLAIM_SPECULATION_AS_FACT``。

诚实边界（写进报告，不藏着）：
    * 本机离线，**无法**做外部事实库比对。所谓"核验"= 与**采集器原始证据**比对，
      不是与互联网真相比对。因此 ``VERIFIED`` 的准确含义是
      "该断言与采集到的原始载荷一致"，而不是"该断言在客观世界为真"。
    * 模型自报的 ``confidence`` 不参与判定（``confidence_is_model_self_report=True``），
      置信度不能替代外部证据。
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import ReviewConfig
from . import semantic_reversal
from .models import (
    CHECK_FAIL,
    CHECK_NEEDS_REVIEW,
    CHECK_NOT_APPLICABLE,
    CHECK_PASS,
    CLAIM_ATTRIBUTION,
    CLAIM_DATE,
    CLAIM_GENERIC,
    CLAIM_NUMBER,
    CLAIM_QUOTE,
    FACT_CONTRADICTED,
    FACT_NOT_APPLICABLE,
    FACT_OUTDATED,
    FACT_PARTIALLY_VERIFIED,
    FACT_UNSUPPORTED,
    FACT_UNVERIFIED,
    FACT_VERIFIED,
    SEVERITY_BLOCKING,
    SEVERITY_MAJOR,
    SEVERITY_MINOR,
    CheckResult,
    ClaimResult,
    Finding,
    ReviewContext,
)

CHECKER = "fact_checker"

#: **失败关闭清单**（V4.2 Phase 1-R / 修复二）。
#:
#: ## 为什么不靠"改 severity"来实现
#:
#: ``severity`` 是**分级**（有多严重），``CheckResult.status`` 是**处置**（能不能放行）。
#: 这两件事以前被绑在一起：``major → NEEDS_REVIEW``。于是"来源之间给出互相矛盾
#: 的事实"这种**永远不可能自动核出结论**的情况，被记成"转人工"，而"转人工"在
#: 自动生产链里没有任何人接——等于放行。本轮把两者拆开：
#:
#:   * ``severity`` 保持原样（既有的分级口径、报告、用例都不动）；
#:   * 下面这些 code 一出现，``check()`` 直接返回 ``CHECK_FAIL``，
#:     不再有"停在 NEEDS_REVIEW 等一个不存在的人"这条路径。
#:
#: 清单与指令「必须自动阻断的 7 类」一一对应：
#:
#: ====================================  ==================================
#: code                                   对应类别
#: ====================================  ==================================
#: ``FACT_SOURCE_CONTRADICTION``          ① 来源间关键事实冲突
#: ``FACT_NUMBER_UNVERIFIED``             ② 关键数字缺少证据
#: ``FACT_NUMBER_ROUNDED``                ② 关键数字被擅自换算/取整
#: ``FACT_BODY_NOT_USABLE``               ③ 正文不可用（本轮新增）
#: ``FACT_EVIDENCE_HASH_MISMATCH``        ⑤ 正文哈希不一致
#: ``FACT_SOURCE_TIME_MISSING``           ⑥ 发布时间缺失/不可用
#: ``FACT_SOURCE_DATE_CONFLICT``          ⑥ 多来源发布时间互相冲突（本轮新增）
#: ``FACT_MODEL_SELF_UNVERIFIED``         ⑦ 核验结果为未知或无法判断
#: ``FACT_EVIDENCE_UNLOCATED``            ⑦ 声称有据却指不出是哪一句
#: ====================================  ==================================
#:
#: ④「来源无法确认」**不在**这张表里：它不需要稿件就能判定，因此由写作前置
#: 闸门（``writer.service.evidence_gate``）与 ``topic_gate`` 更早拦住，见
#: 两份报告里的"分层"说明。
#:
#: ⑥ 的**过期**分支同样不在这里：过期依赖"现在"，只由 ``topic_gate`` 判定一次。
#: 在核验阶段再判一次，会让同一条内容随运行时刻得出不同结论。
FAIL_CLOSED_CODES = frozenset({
    "FACT_SOURCE_CONTRADICTION",
    "FACT_NUMBER_UNVERIFIED",
    "FACT_NUMBER_ROUNDED",
    "FACT_BODY_NOT_USABLE",
    "FACT_EVIDENCE_HASH_MISMATCH",
    "FACT_EVIDENCE_UNLOCATED",
    "FACT_SOURCE_TIME_MISSING",
    "FACT_SOURCE_DATE_CONFLICT",
    "FACT_MODEL_SELF_UNVERIFIED",
})

#: ``body_usable_as_evidence`` 返回的"不可用原因"里，属于**证据本身有缺陷**的前缀。
#:
#: ``source_not_approved`` 刻意**不在**其中：来源未审批时正文仍可作为**背景**
#: （写作提示词的 B 段），这是 V4.2-B1.2 已确定的分工，不能在这里推翻。
_BODY_DEFECT_PREFIXES = (
    "content_status=",
    "content_empty",
    "content_sha256_invalid",
    "published_at_unusable",
)

#: 模型派生字段，不能当证据
_MODEL_KEYS = ("summary_by_model", "model_summary", "llm_summary", "ai_summary",
               "rewritten_title", "llm_title", "model_facts", "ai_facts")

#: 伪造采访/独家（§4 第 6 条）
_FAKE_ATTRIBUTION = (
    "记者了解到", "记者获悉", "据记者", "采访了", "独家专访", "独家获悉",
    "笔者亲历", "我亲眼", "我现场", "内部人士透露", "知情人士独家", "本台记者",
)

#: 把推测写成事实
_SPECULATION = (
    "这意味着", "这说明", "这就意味着", "显然", "毫无疑问", "无疑是",
    "必定", "势必", "必将", "必然", "注定", "可以断定", "可以确定",
    "可以确认", "由此可见", "不出意外",
)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(万|亿|千|百|元|美元|人|次|场|分|秒|天|年|月|日|岁|"
    r"个百分点|%|％|倍|公里|米|公斤|吨|票)"
)
#: D-046：C2（本模块）与 C3（``ttauto.validator``）**共用**的量词与单位表。
#: 只针对阿拉伯数字：「一个」「两天」这类中文数词的虚指不在核验范围。
#: 是 D-045 之前两层各自单位表的并集，再加上缺口 8 的量词（家/个/起/项/届/…）；
#: 只增不减，因此只会多核验、不会少核验。正则按长度降序拼接，长单位优先
#: （「个百分点」先于「个」，「分钟」先于「分」，「千米」先于「千」）。
CLAIM_UNITS: Tuple[str, ...] = (
    # 缺口 8 的量词（负责人 D-046 点名的最小集合）
    "家", "个", "名", "位", "人", "次", "起", "项", "场", "届", "种", "条", "件",
    "户", "所", "座", "支", "枚", "台", "辆", "架", "艘", "吨", "元", "万", "亿",
    "%", "年", "岁", "天", "小时", "分钟", "公里", "米",
    # D-045 之前 C2 已有
    "千", "百", "美元", "分", "秒", "月", "日", "个百分点", "％", "倍", "公斤", "票",
    # D-045 之前 C3 已有
    "千米",
    # D-050：体育与生活类稿件常见量词/单位（只增不减；理由见 DECISIONS D-050）
    "例", "人次", "球", "局", "盘", "轮", "圈", "杆", "块", "首", "篇", "份",
    "张", "间", "层", "头", "只", "双", "杯", "斤", "克", "千克", "厘米", "毫米",
    "平方米", "平方公里", "亩", "度", "摄氏度", "℃", "人民币",
    # D-050 第 8 项：「例次」与「例」分开（「58 例」不为「58 例次」背书）
    "例次",
)
#: D-050：量级词（千/百/万/亿及其组合）。量级只是数值的一部分，不是完整单位：
#: 「3.5 万元」的单位是「万元」，「3.5 万人」是「万人」，只写「3.5 万」就是「万」，
#: 三者互不背书。
_MAGNITUDE_PATTERN = r"(?:[千百](?:万|亿)?|万亿?|亿)"
_MAGNITUDES = frozenset({"千", "百", "万", "亿"})
_BASE_UNITS: Tuple[str, ...] = tuple(sorted(
    {u for u in CLAIM_UNITS if u not in _MAGNITUDES}, key=len, reverse=True))
_BASE_UNIT_PATTERN = "(?:" + "|".join(re.escape(u) for u in _BASE_UNITS) + ")"
#: D-050 第 5 项：约数词。量级与基本单位之间（「3 万多人」「3 万余元」）或数字与
#: 单位之间（「30 多万人」「300余名」「10 来个」）的约数词被跨过去，并**保留在单位
#: 串里参与比对**：「万多人」≠「万人」≠「万多元」，「万多」≠「万」。「来」只在后面
#: 紧跟单位时才算约数词（避免把「3 万来自…」读成约数）。
_APPROX_PATTERN = r"(?:[多余几]|来(?=" + _BASE_UNIT_PATTERN + r"|" + _MAGNITUDE_PATTERN + r"))"
#: group(1) = 完整数字（含小数），group(2) = **完整单位**（D-050：量级 + 紧随的
#: 基本单位一起捕获，如「万元」「亿美元」「千万人次」；没有基本单位时只有量级；
#: 第 5 项起约数词也在单位串里，如「万多人」「万余元」「多万人」「余名」「万多」）。
#: 两层（C2 ``verify_claim`` / ``specific_claim_evidenced`` 与 C3 抽取）共用这一对象。
#: D-050 第 8 项（R1）：量级 + 约数词 + 第二个量级连写（「3 千多万元」「2 百余万人」
#: 「1 千余万人次」）时，第二个量级与其后的基本单位一并捕获，单位串为「千多万元」
#: 「百余万人」「千余万人次」，互不背书。
_SECOND_MAGNITUDE_PATTERN = r"(?:万亿?|亿)"
CLAIM_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*("
    + "(?:" + _APPROX_PATTERN + ")?"
    + "(?:" + _MAGNITUDE_PATTERN
    + "(?:" + _APPROX_PATTERN
    + "(?:" + _SECOND_MAGNITUDE_PATTERN + "(?:" + _APPROX_PATTERN + ")?)?"
    + ")?"
    + "(?:" + _BASE_UNIT_PATTERN + ")?"
    + "|" + _BASE_UNIT_PATTERN + ")"
    + r")"
)
#: 比分 / 区间（如「3:1」「3比1」「3-5」）。D-049：两侧按完整数字（含小数）捕获，
#: 且不得从「3.5」里拆出「5」再和后面的数字拼成区间；成对出现才算有据。
SCORE_RE = re.compile(
    r"(?<![.\d])(\d+(?:\.\d+)?)\s*[-–—~至比:：]\s*(\d+(?:\.\d+)?)(?![.\d])"
)
_DATE_RE = re.compile(
    r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})"
    r"|(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
_QUOTE_RE = re.compile(r"[「『\"“]([^」』\"”]{4,120})[」』\"”]")
_ATTRIB_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z]{2,20})(表示|宣布|称|指出|透露|强调|回应说)"
)
_CLAIM_SEP = re.compile(r"[。！？；\n!?;]")

#: 引号/括号配对（用于"不在包裹结构内部切句"）
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", "（": "）", "(": ")"}


def _sentences(text: str) -> List[str]:
    """按句末标点切句，**但绝不在引号/括号内部切**。

    这是一个真实缺陷的修复记录：``赛后她表示：「我今天状态只有六成。」``
    若直接按「。」切，会切成 ``…：「我今天状态只有六成`` 和一个孤立的 ``」``，
    引语从此再也不会被 ``_QUOTE_RE`` 匹配到 —— **虚构引语整体逃过核验**。
    引语恰恰是最需要核验的内容，也最容易被朴素切句切坏。
    """
    out: List[str] = []
    buf: List[str] = []
    stack: List[str] = []

    for ch in text or "":
        if ch in _QUOTE_PAIRS:
            stack.append(_QUOTE_PAIRS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        elif ch in "。！？；\n!?;" and not stack:
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
            continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


#: 采集元数据键（子串匹配，小写）：它们的值描述「怎么抓到的」，不是来源陈述的事实。
_COLLECTION_META_KEY_PARTS = (
    "url", "uri", "link", "feed", "image", "cover", "collected", "content_status",
    "source_name", "list_time", "origin_source", "cluster_id", "trend_id",
)
_URL_LIKE_RE = re.compile(r"^\s*(?:https?:)?//", re.IGNORECASE)


def _is_collection_meta_key(key: Any) -> bool:
    k = str(key).lower()
    if any(m in k for m in _MODEL_KEYS):
        return True
    return k == "id" or k.endswith("_id") or any(p in k for p in _COLLECTION_META_KEY_PARTS)


def _is_url_like(val: Any) -> bool:
    return isinstance(val, str) and bool(_URL_LIKE_RE.match(val))


def news_block_of(topic: Dict[str, Any]) -> Dict[str, Any]:
    from . import source_registry as sr

    return sr.news_block(topic or {})


def granted_title_texts(topic: Dict[str, Any]) -> List[str]:
    """标题里的数字**能否**算有据：仅当 SOURCE_APPROVED 且正文可作证据时，返回原文标题。

    D-045（负责人 2026-11-22 05:34 裁定）：新闻任务里，只有已批准来源、正文可作证据
    （:func:`body_usable_as_evidence` 通过）时，原文标题里的数字才进白名单；
    热榜标题（抖音/头条等未批准来源）、KNOWN/UNKNOWN 来源的标题一律不算。
    取不到判定 → 空（失败关闭）。
    """
    from . import source_registry as sr

    topic = topic or {}
    news = sr.news_block(topic)
    if not news:
        return []
    try:
        ok, _reason = sr.body_usable_as_evidence(topic)
    except Exception:                       # 依赖异常 → 失败关闭
        return []
    if not ok:
        return []
    out: List[str] = []
    for val in (topic.get("title"), news.get("title")):
        text = str(val or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def build_evidence_text(topic: Dict[str, Any]) -> str:
    """**数字白名单**证据文本：``allowed_numbers`` 的唯一来源。

    D-045 起只含：①已批准来源且正文可作证据时的原文标题（见
    :func:`granted_title_texts`）；②可用的主来源正文；③可用的 merged 正文。
    来源名、``hot_value``、``rank``、``extra``、``source_url``、``collected_at``、
    ``trend_id`` 都不在其中——它们是采集元数据或未批准平台的指标，不是已批准来源
    对事实的陈述。

    锚定 / 语义反转 / 引语比对需要完整的选题文本（标题必须在第一行），那是
    :func:`build_context_text` 的职责，**不得**拿它来产生白名单数字。
    """
    parts: List[str] = list(granted_title_texts(topic))
    body = usable_body_text(topic)
    if body:
        parts.append(body)
    for _key, merged_body in iter_merged_usable_bodies(topic):
        if merged_body:
            parts.append(merged_body)
    return "\n".join(parts)


def build_context_text(topic: Dict[str, Any]) -> str:
    """选题上下文文本：用于**锚定、语义反转、引语比对**，不产生白名单数字。

    标题放第一行（:func:`is_anchored` 依赖这一点）。保持 D-045 之前的内容范围
    （标题/来源名/热榜数值/内容类 ``extra``/可用正文），只去掉采集元数据。
    把标题从这里拿掉会让热榜与 KNOWN 来源的断言失去锚点——即放松 UNSUPPORTED
    判定，所以锚定口径不随白名单一起收紧。

    模型派生字段一律排除。

    ## V4.2-B1.2：正文进入证据的条件

    正文**只有**在 :func:`content_quality.source_registry.body_usable_as_evidence`
    判定通过（正文完整 + 哈希合法 + 来源已获批 + 原文发布时间已知）时才拼进来。

    这一点是刻意设计成"**一个字符串、一个白名单**"的：
    ``allowed_numbers(build_evidence_text(topic))`` 因此天然与"能当依据的材料"
    完全一致，不存在"核验用的文本"和"白名单用的文本"两份口径漂移的可能。
    这正是 B1.1 审计发现的 F-08（四处各自定义"已知事实"）的根因。

    未获批来源的正文**不进入**任何比对（含语义反转）：用一段未经验证的文本
    去判定"稿件是否歪曲原文"，本身就是用一个未确认的前提推出结论。
    """
    topic = topic or {}
    extra = topic.get("extra") or {}
    parts: List[str] = []
    # D-045：``source_url`` / ``collected_at`` / ``trend_id`` 是**采集元数据**
    # （抓取地址、抓取时刻、条目标识），不是来源对事实的陈述，一律不进证据文本——
    # 否则采集时刻的时/分/秒、URL 路径里的年月日会被当成「已核实数字」。
    for key in ("title", "source"):
        val = topic.get(key)
        if val:
            parts.append(str(val))
    for key in ("hot_value", "rank"):
        val = topic.get(key)
        if val is not None:
            parts.append(str(val))
    # 新闻任务（有 news 块）的 ``extra`` 只有 feed_url / source_name / content_status，
    # 全是采集元数据 → 整体不参与；热榜任务的 ``extra`` 剔除 URL/标识/封面类键值。
    if not news_block_of(topic):
        for key, val in extra.items():
            if _is_collection_meta_key(key):
                continue
            if isinstance(val, (str, int, float)):
                if not _is_url_like(val):
                    parts.append(str(val))
            elif isinstance(val, (list, tuple)):
                parts.extend(str(v) for v in val
                             if isinstance(v, (str, int, float)) and not _is_url_like(v))
    body = usable_body_text(topic)
    if body:
        parts.append(body)
    for _key, merged_body in iter_merged_usable_bodies(topic):
        if merged_body:
            parts.append(merged_body)
    return "\n".join(parts)


def usable_body_text(topic: Dict[str, Any]) -> str:
    """可作证据的正文纯文本；不可用时返回空串（**不返回"截断版"或"部分版"**）。

    只返回**主来源** ``news`` 块的正文。merged 来源由
    :func:`iter_merged_usable_bodies` / :func:`evidence_body_text` 另行纳入，
    以免改变既有「usable_body_text == news.content」的口径。
    """
    from . import source_registry as sr

    ok, _reason = sr.body_usable_as_evidence(topic)
    if not ok:
        return ""
    return str((sr.news_block(topic).get("content") or ""))


def iter_merged_usable_bodies(topic: Dict[str, Any]) -> List[Tuple[str, str]]:
    """返回已通过 ``merged_body_usable_as_evidence`` 的 (source_key, content) 列表。"""
    from . import source_registry as sr

    out: List[Tuple[str, str]] = []
    seen_sha: Set[str] = set()
    primary = sr.news_block(topic)
    primary_sha = str(primary.get("content_sha256") or "").strip().lower()
    if primary_sha:
        seen_sha.add(primary_sha)
    for entry in (topic or {}).get("merged_sources") or []:
        if not isinstance(entry, dict):
            continue
        ok, _reason = sr.merged_body_usable_as_evidence(entry)
        if not ok:
            continue
        content = str(entry.get("content") or entry.get("text") or "")
        sha = str(entry.get("content_sha256") or "").strip().lower()
        if sha and sha in seen_sha:
            continue
        if sha:
            seen_sha.add(sha)
        key = str(entry.get("source_key") or entry.get("url") or "")
        out.append((key, content))
    return out


def evidence_body_text(topic: Dict[str, Any]) -> str:
    """所有可用于定位摘录的正文（主来源 + 可用 merged 来源）。"""
    parts: List[str] = []
    primary = usable_body_text(topic)
    if primary:
        parts.append(primary)
    parts.extend(body for _key, body in iter_merged_usable_bodies(topic))
    return "\n".join(parts)


def build_meta_evidence_text(topic: Dict[str, Any]) -> str:
    """只含选题元数据、不含任何正文的证据文本。

    用于依据定位：如果把 merged 正文拼进「元数据」，摘录会被记成 ``meta``，
    从而绕过 ``FACT_EVIDENCE_UNLOCATED``。S.3 扩大白名单时必须把正文排除在外。
    """
    topic = topic or {}
    return build_context_text({**topic, "news": {}, "merged_sources": []})


def evidence_policy(topic: Dict[str, Any]) -> Dict[str, Any]:
    """本次核验的正文证据口径快照（写进 ``CheckResult.data``，便于报告解释）。"""
    from . import source_registry as sr

    news = sr.news_block(topic)
    if not news:
        return {"has_news": False, "included_body": False,
                "reason": "no_news_block", "source_grade": "",
                "published_at": ""}
    profile = sr.resolve(topic)
    grade = profile.effective_status if profile else sr.SOURCE_UNKNOWN
    ok, reason = sr.body_usable_as_evidence(topic)
    merged = iter_merged_usable_bodies(topic)
    return {
        "has_news": True,
        "included_body": bool(ok),
        "reason": reason,
        "source_grade": grade,
        "source_key": str(news.get("source_key") or ""),
        "published_at": str(news.get("published_at") or ""),
        "published_at_status": str(news.get("published_at_status") or ""),
        "content_status": str(news.get("content_status") or ""),
        "content_sha256": str(news.get("content_sha256") or ""),
        "body_chars": len(str(news.get("content") or "")),
        "included_merged_body_count": len(merged),
        "included_merged_source_keys": [key for key, _body in merged],
    }


def allowed_numbers(evidence: str) -> Set[str]:
    """证据里出现过的**全部**数字串（原样，不做任何归一化）。

    D-045：白名单数字只来自 :func:`build_evidence_text`（已批准来源且正文可作证据时的
    原文标题与正文）；采集时刻、URL、采集元数据、来源名、热榜数值与标题均不产生数字。
    """
    return {m.group(0) for m in _NUM_RE.finditer(evidence or "")}


def allowed_unit_pairs(evidence: str) -> Set[Tuple[str, str]]:
    """证据里「完整数字 + 量词/单位」的配对（含小数，不拆开）。

    D-049：来源是「3.5 万」不得为「3.5%」或「3.5 个百分点」背书；
    「58 家」不得改写成「58 人/天/万元」还通过。
    """
    return {(m.group(1), m.group(2)) for m in CLAIM_UNIT_RE.finditer(evidence or "")}


def allowed_score_pairs(evidence: str) -> Set[Tuple[str, str]]:
    """证据里作为比分/区间**成对出现**的数字。

    D-049：正文里分别出现 3 和 1，不能因此放过「比分 3:1」。
    同一对数字以 SCORE_RE 认可的分隔符出现（「3:1」「3：1」「3 比 1」等）才算有据。
    """
    return {(m.group(1), m.group(2)) for m in SCORE_RE.finditer(evidence or "")}


def specific_claim_evidenced(
    claim: str,
    *,
    allowed: Set[str],
    unit_pairs: Set[Tuple[str, str]],
    score_pairs: Set[Tuple[str, str]],
) -> bool:
    """一段已抽出的数字型断言是否有据。C2 与 C3 共用同一组谓词。

    * 比分/区间：必须在证据里成对出现；
    * 带量词/单位（含 % / ％）：数字与单位必须按对出现；
    * 其余：按完整数字串（含小数）核验，不得把「3.5」拆成 3 和 5。
    """
    scores = list(SCORE_RE.finditer(claim or ""))
    units = list(CLAIM_UNIT_RE.finditer(claim or ""))
    if scores and not all((m.group(1), m.group(2)) in score_pairs for m in scores):
        return False
    if units and not all((m.group(1), m.group(2)) in unit_pairs for m in units):
        return False
    if scores or units:
        return True
    nums = [m.group(0) for m in _NUM_RE.finditer(claim or "")]
    if not nums:
        return True
    return all(n in allowed for n in nums)


_SHANGHAI = timezone(timedelta(hours=8))


def publish_date_of(topic: Dict[str, Any]) -> Optional[Tuple[int, int, int]]:
    """原文发布日期（Asia/Shanghai 的 年/月/日），**仅当正文可作证据时**才有值。

    D-045：原文发布时间只作为「日期语义」证据，**不**拆成独立数字进白名单。
    前提与正文一致（已批准来源 + 发布时间状态 OK），所以未获批来源的发布时间
    同样不能为日期背书。取不到/解析失败 → ``None``（失败关闭）。
    """
    from . import source_registry as sr

    try:
        ok, _reason = sr.body_usable_as_evidence(topic)
    except Exception:                       # 依赖异常 → 失败关闭
        return None
    if not ok:
        return None
    text = str((sr.news_block(topic) or {}).get("published_at") or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("/", "-"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(_SHANGHAI)
    return (dt.year, dt.month, dt.day)


def mask_publish_dates(text: str, pub: Optional[Tuple[int, int, int]]) -> Tuple[str, List[str]]:
    """把**与原文发布日期完全一致**的日期表达从文本里抹掉，返回 (抹后文本, 命中列表)。

    只认完整的日期表达：``2026年11月22日`` / ``2026-11-22`` 要求年月日都等于发布日期；
    ``11月22日`` 要求月日相等。抹掉后其中的 11/22 不会再作为独立数字去查白名单，
    也**不会**让文中其他的「22 人」「第 05 场」沾光。月份单独出现（``11月``）、
    只有日（``22日``）、年份单独出现（``2026年``）都不算日期表达，仍按数字白名单判定。
    """
    if not text or not pub:
        return text or "", []
    hits: List[str] = []
    out: List[str] = []
    pos = 0
    for m in _DATE_RE.finditer(text):
        g = m.groups()
        try:
            if g[0] is not None:
                same = (int(g[0]), int(g[1]), int(g[2])) == pub
            else:
                same = (int(g[3]), int(g[4])) == (pub[1], pub[2])
        except (TypeError, ValueError):
            same = False
        if not same:
            continue
        end = m.end()
        if end < len(text) and text[end] in "日号":      # 完整写法「2026年11月22日」的尾字
            end += 1
        out.append(text[pos:m.start()])
        out.append(" ")
        hits.append(text[m.start():end])
        pos = end
    out.append(text[pos:])
    return "".join(out), hits


def _rounded_variants(value: str) -> Set[str]:
    """生成"被换算/取整后的写法"，用于识别 §4 第 3 条（擅自换算单位）。"""
    out: Set[str] = set()
    try:
        num = float(value)
    except (TypeError, ValueError):
        return out
    if num >= 10000:
        out.add(f"{num / 10000:.0f}")
        out.add(f"{num / 10000:.1f}".rstrip("0").rstrip("."))
        # 截断写法（"16958527" 写成 "1695 万"）——这是最常见的"未经授权换算"
        out.add(str(int(num // 10000)))
    if num >= 100000000:
        out.add(f"{num / 100000000:.1f}".rstrip("0").rstrip("."))
        out.add(str(int(num // 100000000)))
    return {v for v in out if v}


@dataclass
class _DraftClaim:
    text: str
    kind: str
    location: str


def extract_claims(ctx: ReviewContext) -> List[_DraftClaim]:
    """从标题 + 正文 + 字幕里抽"可核验的具体断言"。"""
    claims: List[_DraftClaim] = []
    seen: Set[str] = set()

    def push(text: str, kind: str, location: str) -> None:
        key = f"{kind}:{text.strip()}"
        if not text.strip() or key in seen:
            return
        seen.add(key)
        claims.append(_DraftClaim(text=text.strip(), kind=kind, location=location))

    # 标题单独作为一条（标题里的数字/绝对化最危险）
    if ctx.title:
        push(ctx.title, CLAIM_GENERIC, "title")

    body_parts = [(f"body#{i + 1}", p) for i, p in enumerate(ctx.paragraphs())]
    for loc, para in body_parts:
        for s in _sentences(para):
            push(s, CLAIM_GENERIC, loc)

    for i, sub in enumerate(getattr(ctx.draft, "subtitles", []) or []):
        push(str(sub), CLAIM_GENERIC, f"subtitles#{i + 1}")

    # 模型自报的 facts：它们本身**不是证据**，只是"待核验的断言"
    for i, item in enumerate(getattr(ctx.draft, "facts", []) or []):
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or "").strip()
        if claim:
            push(claim, CLAIM_GENERIC, f"facts#{i + 1}")
    return claims


def _finding(code: str, message: str, *, severity: str, location: str,
             evidence: str, suggestion: str, basis: str) -> Finding:
    return Finding(code=code, message=message, severity=severity,
                   location=location, evidence=evidence, suggestion=suggestion,
                   basis=basis, checker=CHECKER)


#: 正文里出现这些词，说明该句本身就在表达"尚未确定"
_UNCERTAINTY_MARKERS = (
    "疑似", "据传", "据悉", "或将", "可能会", "尚不确定", "尚未证实", "未经证实",
    "有待核实", "预计", "传闻", "消息人士称", "尚未确认", "尚不清楚",
)


#: D-051 第 2 项：稿件句自身保留的「同等不确定表述」。按来源标记分组，只认同组：
#: * 预测族（来源「预计」「或将」「可能会」）：稿件保留预测性表述即可；
#: * 未证实组（来源「疑似」「尚未证实」「未经证实」「有待核实」「尚不确定」「尚未确认」
#:   「尚不清楚」）：稿件须保留同组表述（D-051 第 2 项清单收窄，负责人 14:52）；
#: * 转述组（来源「据悉」「据传」「传闻」「消息人士称」）：稿件须保留同组表述；
#:   转述组与未证实组互不背书（「疑似」↔「据悉」双向都拦）。
#: 「拟」排除「模拟/虚拟/草拟/比拟/拟人」，「可能」排除「不可能」，避免把确定表述误认成保留。
_FORECAST_SOURCE_MARKERS = frozenset({"预计", "或将", "可能会"})
_UNCONFIRMED_SOURCE_MARKERS = frozenset(
    {"疑似", "尚未证实", "未经证实", "有待核实", "尚不确定", "尚未确认", "尚不清楚"})
_HEARSAY_SOURCE_MARKERS = frozenset({"据悉", "据传", "传闻", "消息人士称"})
#: D-051 第 2b 项（负责人 15:07）：
#: * 「计划」排除已发生用法：按计划、如计划、计划内已；
#: * 「拟」只认白名单：拟于、拟将、拟在、拟定于、拟举办、拟开展（摹拟/模拟/拟合/拟态/虚拟等都不算）；
#: * 「可能」「可能会」排除：尽可能、不可能、不太可能、绝无可能、无可能（后三者另由否定词表兜住）。
_FORECAST_DRAFT_HEDGE_RE = re.compile(
    r"预计|预估|估计|(?<![按如])计划(?!内已)|有望|或将"
    r"|(?<![尽不无])可能会|(?<![尽不无])可能"
    r"|(?<![模虚草比摹])拟(?:于|将|在|定于|举办|开展)")
_UNCONFIRMED_DRAFT_HEDGE_RE = re.compile(
    r"疑似|尚未证实|未经证实|有待核实|尚不确定|尚未确认|尚不清楚")
_HEARSAY_DRAFT_HEDGE_RE = re.compile(r"据悉|据传|传闻|消息人士称")
#: D-051 第 2 项清单收窄：保留表述须与该数字处于同一分句（按下列标点切分）
_HEDGE_CLAUSE_SEP_RE = re.compile(r"[，；。！？、：,;!?:]")
#: D-051 第 2b 项：表述前（同一分句内、表述之前任意位置）出现下列否定 / 反义词时不算保留；
#: 拿不准一律按未保留（失败关闭）。
_HEDGE_NEGATION_PREFIXES = ("并非", "不是", "非", "不", "不太", "绝无", "无", "未", "没有",
                            "已", "已按", "已经按")


def _draft_keeps_uncertainty(draft_sentence: str, source_marker: str, anchor: str = "") -> str:
    """稿件句是否就 ``anchor``（稿件里的数字/引语摘录）保留了与来源标记同组的不确定表述。

    返回命中的表述（无则空串）。D-051 第 2 项清单收窄（负责人 14:52）：
    * 只认同组（见上方分组）；来源标记不在任何组 → 不认；
    * 作用范围是分句：表述须与 ``anchor`` 在同一分句（「，；。！？」及半角 ,;!? 切分），且
      出现在 ``anchor`` 之前，或紧跟在 ``anchor`` 之后（中间只允许空白）直接修饰它；
    * ``anchor`` 为空或在稿件句里找不到 → 不认（从严）；``anchor`` 出现多次时每处都须满足。
    """
    if source_marker in _FORECAST_SOURCE_MARKERS:
        pattern = _FORECAST_DRAFT_HEDGE_RE
    elif source_marker in _UNCONFIRMED_SOURCE_MARKERS:
        pattern = _UNCONFIRMED_DRAFT_HEDGE_RE
    elif source_marker in _HEARSAY_SOURCE_MARKERS:
        pattern = _HEARSAY_DRAFT_HEDGE_RE
    else:
        return ""
    s = draft_sentence or ""
    if not anchor or anchor not in s:
        return ""
    hedges = list(pattern.finditer(s))
    if not hedges:
        return ""
    seps = [m.start() for m in _HEDGE_CLAUSE_SEP_RE.finditer(s)]
    found = ""
    pos = s.find(anchor)
    while pos >= 0:
        end = pos + len(anchor)
        c_start = max([x + 1 for x in seps if x < pos], default=0)
        hit = ""
        for h in hedges:
            if h.start() < c_start:
                continue
            # D-051 第 2b 项：同一分句内、表述之前有否定 / 反义词 → 该表述不算保留
            if any(neg in s[c_start:h.start()] for neg in _HEDGE_NEGATION_PREFIXES):
                continue
            if c_start <= h.start() < pos:
                hit = h.group(0)
                break
            gap = s[end:h.start()]
            if h.start() >= end and gap.strip() == "" and "\n" not in gap:
                hit = h.group(0)
                break
        if not hit:
            return ""
        found = found or hit
        pos = s.find(anchor, pos + 1)
    return found


def _sentences_of(text: str) -> List[str]:
    return [s for s in re.split(r"[。！？；\n]", text or "") if s.strip()]


def _norm_ws(text: str) -> str:
    """D-050 第 8 项（R0）：定位依据句前的规范化——去掉全部空白（含全角空格）。

    稿件摘录与来源正文**做同一规范化**后再比对，「300 余名」与「300余名」、
    「3.5 万元」与「3.5万元」视为同一写法。只用于定位依据句，不用于放行数字。
    """
    return re.sub(r"\s+", "", text or "")


def _numeric_key_in(key: Tuple[str, ...], text: str) -> bool:
    """``text`` 里是否出现与 ``key`` 语义相同的数字断言（同一正则、同一完整单位/配对）。"""
    kind = key[0]
    if kind == "unit":
        return any((m.group(1), m.group(2)) == key[1:] for m in CLAIM_UNIT_RE.finditer(text or ""))
    if kind == "score":
        return any((m.group(1), m.group(2)) == key[1:] for m in SCORE_RE.finditer(text or ""))
    if kind == "num":
        return any(m.group(0) == key[1] for m in _NUM_RE.finditer(text or ""))
    return False


def _locate_excerpt_source(excerpt: str, meta_text: str, body_text: str) -> str:
    """判断依据落在哪类材料：``meta`` / ``news_body`` / 空串（未定位）。

    元数据优先：同一个数字如果元数据里也有，就记 ``meta``——因为那一条**不需要**
    额外的定位证据，不会引入"因正文而通过"的宽松口径。
    """
    if not excerpt:
        return ""
    if meta_text and excerpt in meta_text:
        return "meta"
    if body_text and excerpt in body_text:
        return "news_body"
    # D-050 第 8 项（R0）：正文按同一规范化（去空白）再比一次；元数据不做此扩展
    if body_text and _norm_ws(excerpt) and _norm_ws(excerpt) in _norm_ws(body_text):
        return "news_body"
    return ""


def verify_claim(
    text: str,
    *,
    location: str,
    evidence_text: str,
    allowed: Set[str],
    source_urls: Sequence[str],
    source_published_at: str,
    checked_at: str,
    meta_text: str = "",
    body_text: str = "",
    evidence_url: str = "",
    evidence_published_at: str = "",
    publish_date: Optional[Tuple[int, int, int]] = None,
    unit_pairs: Optional[Set[Tuple[str, str]]] = None,
    score_pairs: Optional[Set[Tuple[str, str]]] = None,
    title_text: str = "",
) -> Tuple[ClaimResult, List[Finding]]:
    """核验单条断言，返回 (ClaimResult, findings)。

    ``meta_text`` / ``body_text`` 用于**定位**依据来源（V4.2-B1.2）：
    只回答"这个数字是在元数据里找到的，还是在正文那一句里找到的"，
    **不改变**任何 PASS/FAIL 规则。

    ``publish_date``（D-045）：原文发布日期，由 :func:`publish_date_of` 给出（仅正文
    可作证据时非空）。与它**日期语义完全一致**的日期表达（``11月22日`` /
    ``2026年11月22日``）视为有据；其数字不会被拆出来进白名单。
    """
    findings: List[Finding] = []
    claim_id = ""
    status = FACT_VERIFIED
    reason = ""
    excerpt = ""
    contradiction = ""

    # ---- 1) 伪造采访/独家 ----
    fake = next((m for m in _FAKE_ATTRIBUTION if m in text), None)
    if fake:
        status = FACT_UNVERIFIED
        reason = f"使用了不可核验的采访性表述「{fake}」，模型无权声称采访/亲历"
        findings.append(_finding(
            "FACT_FAKE_ATTRIBUTION", reason, severity=SEVERITY_BLOCKING,
            location=location, evidence=text,
            suggestion="删除采访/亲历类表述，改为转述公开信息",
            basis="§4 第 6 条：不得伪造专家/媒体/官方发言"))
        return ClaimResult(
            claim_id=claim_id, claim_text=text, claim_type=CLAIM_ATTRIBUTION,
            source_urls=list(source_urls), source_published_at=source_published_at,
            checked_at=checked_at, verification_status=status, confidence=0.0,
            evidence_excerpt="", contradiction="", reason=reason,
            location=location), findings

    # ---- 2) 引语 ----
    for m in _QUOTE_RE.finditer(text):
        quoted = m.group(1).strip()
        if quoted and quoted in evidence_text:
            status = FACT_VERIFIED
            excerpt = quoted
        elif quoted:
            status = FACT_UNVERIFIED
            reason = f"引语「{quoted[:30]}」在原始证据中找不到出处"
            findings.append(_finding(
                "FACT_FAKE_QUOTE", reason, severity=SEVERITY_BLOCKING,
                location=location, evidence=quoted,
                suggestion="删除该引语，或改为不加引号的转述",
                basis="§4 第 6 条：不得伪造引语"))

    # D-045：与原文发布日期语义一致的日期表达先抹掉，再做数字/日期判定。
    num_text, publish_date_hits = mask_publish_dates(text, publish_date)

    # ---- 3) 数字（含擅自换算）----
    # D-046：用 C2/C3 共用的 CLAIM_UNIT_RE（缺口 8：「11 家」「64 个」也核验）。
    # 旧 ``_UNIT_RE`` 仍只用于 merged 正文的跨来源冲突比对，不在此处使用。
    # D-049：量词/单位与数字绑定；比分成对出现。缺省空集 = 失败关闭（不得回退到
    # 「只看数字、不看单位」的旧口径）。
    if unit_pairs is None:
        unit_pairs = set()
    if score_pairs is None:
        score_pairs = set()
    numeric_status = None
    #: D-050 第 8 项（R0）：已核验数字的 (键, 稿件摘录)；首个用于定位依据句
    numeric_hits: List[Tuple[Tuple[str, ...], str]] = []
    for m in CLAIM_UNIT_RE.finditer(num_text):
        raw_num, unit = m.group(1), m.group(2)
        whole = m.group(0)
        if (raw_num, unit) in unit_pairs:
            numeric_status = FACT_VERIFIED
            excerpt = excerpt or whole
            numeric_hits.append((("unit", raw_num, unit), whole))
            continue
        # 是否是把允许值换算/取整后的写法？
        rounded_from = next(
            (v for v in allowed
             if raw_num in _rounded_variants(v) or raw_num == str(int(float(v) // 1))),
            None)
        if rounded_from:
            numeric_status = FACT_PARTIALLY_VERIFIED
            reason = (f"「{whole}」疑似把来源数值 {rounded_from} 换算/取整后使用；"
                      "§4 要求关键数字原样照抄")
            findings.append(_finding(
                "FACT_NUMBER_ROUNDED", reason, severity=SEVERITY_BLOCKING,
                location=location, evidence=whole,
                suggestion=f"改为原样写 {rounded_from}，或直接不提该数字",
                basis="§4 第 3 条：不得对来源数据擅自换算/取整/改单位"))
            continue
        numeric_status = FACT_UNVERIFIED
        reason = f"数字「{whole}」不在原始证据中"
        findings.append(_finding(
            "FACT_NUMBER_UNVERIFIED", reason, severity=SEVERITY_BLOCKING,
            location=location, evidence=whole,
            suggestion="删除该数字，或改为不含数字的概括表述",
            basis="§4 第 1 条：不得编造任何数字"))
        break

    # D-046 / D-049：比分 / 区间必须在证据里成对出现（不得用分属不同片段的数字拼出）
    if numeric_status != FACT_UNVERIFIED:
        for m in SCORE_RE.finditer(num_text):
            nums = (m.group(1), m.group(2))
            if nums in score_pairs:
                if numeric_status is None:
                    numeric_status = FACT_VERIFIED
                excerpt = excerpt or m.group(0)
                numeric_hits.append((("score",) + nums, m.group(0)))
                continue
            numeric_status = FACT_UNVERIFIED
            reason = f"比分/区间「{m.group(0)}」不在原始证据中"
            findings.append(_finding(
                "FACT_NUMBER_UNVERIFIED", reason, severity=SEVERITY_BLOCKING,
                location=location, evidence=m.group(0),
                suggestion="删除该比分/区间，或改为不含数字的概括表述",
                basis="§4 第 1 条：不得编造任何数字"))
            break

    if numeric_status == FACT_VERIFIED:
        status = FACT_VERIFIED
    elif numeric_status is not None:
        status = numeric_status

    # ---- 4) 裸数字（无单位，长度 >= 3）----
    if numeric_status is None:
        for m in _NUM_RE.finditer(num_text):
            val = m.group(0)
            if len(val) < 3:
                continue
            if val in allowed:
                status = FACT_VERIFIED
                excerpt = excerpt or val
                numeric_hits.append((("num", val), val))
            else:
                status = FACT_UNVERIFIED
                reason = f"数字「{val}」不在原始证据中"
                findings.append(_finding(
                    "FACT_NUMBER_UNVERIFIED", reason, severity=SEVERITY_BLOCKING,
                    location=location, evidence=val,
                    suggestion="删除该数字或改为概括表述",
                    basis="§4 第 1 条：不得编造任何数字"))
                break

    # ---- 5) 日期 ----
    if numeric_status is None and status == FACT_VERIFIED:
        dm = _DATE_RE.search(num_text)
        if dm:
            groups = [g for g in dm.groups() if g]
            if not all(g in allowed or str(int(g)) in allowed for g in groups):
                status = FACT_PARTIALLY_VERIFIED
                reason = "日期无法在原始证据中直接对应"
                findings.append(_finding(
                    "FACT_DATE_UNVERIFIED", reason, severity=SEVERITY_MAJOR,
                    location=location, evidence=dm.group(0),
                    suggestion="补来源时间，或删去具体日期",
                    basis="§4 第 9 条：必须核对发布时间与事件时间"))

    # ---- 6) 推测当事实 ----
    spec = next((w for w in _SPECULATION if w in text), None)
    if spec and status == FACT_VERIFIED:
        status = FACT_PARTIALLY_VERIFIED
        reason = reason or f"以「{spec}」把推测表述成结论"
        findings.append(_finding(
            "FACT_SPECULATION_AS_FACT", reason, severity=SEVERITY_MAJOR,
            location=location, evidence=text[:120],
            suggestion="改为「可能/或许/从公开信息看」等限定表述",
            basis="§4 第 4 条：不得把推测写成事实"))

    if status == FACT_VERIFIED and not reason and publish_date_hits:
        reason = (f"日期「{'、'.join(publish_date_hits)}」与原文发布日期一致"
                  "（按日期语义匹配，不拆成独立数字）")
    if status == FACT_VERIFIED and not reason:
        reason = "断言与原始证据一致（离线核验，仅比对采集载荷）"

    # ---- 7) 依据定位（V4.2-B1.2）----
    # 只记录"在哪找到的"，不改规则。真正的强制约束在 check() 里：
    # 一旦 VERIFIED 且 evidence_source == "news_body"，就必须能指出是哪一句。
    evidence_source = _locate_excerpt_source(excerpt, meta_text, body_text)
    excerpt_sha = ""
    if excerpt and evidence_source == "news_body":
        from .evidence_linkage import evidence_excerpt_sha256
        excerpt_sha = evidence_excerpt_sha256(excerpt)

        # 正文那句话本身在表达"尚未确定"→ 不得据此断言为确定事实。
        # 这是指令「正文中存在不确定信息时必须保留不确定性」的落地：
        # 素材自己都说"疑似"，稿件却写成"确定"，那是在替来源下结论。
        host_sentence = next(
            (s for s in _sentences_of(body_text) if excerpt in s), "")
        # D-051 第 2 项：稿件句自身保留同族不确定表述的，不再记；稿件去掉了仍拦。
        uncertain = next((m for m in _UNCERTAINTY_MARKERS if m in host_sentence
                          and not _draft_keeps_uncertainty(text, m, excerpt)), None)
        if uncertain and status == FACT_VERIFIED:
            status = FACT_PARTIALLY_VERIFIED
            reason = (f"依据句含不确定性表述「{uncertain}」，"
                      "素材本身尚未确定，稿件不得写成确定事实")
            findings.append(_finding(
                "FACT_EVIDENCE_UNCERTAIN", reason, severity=SEVERITY_MAJOR,
                location=location, evidence=host_sentence[:160],
                suggestion="改为「据…报道，疑似…」等保留不确定性的表述",
                basis="§六.8：正文存在不确定信息时必须保留不确定性"))

    # D-050 第 8 项（R0）：数字摘录定位依据句，失败即收紧。
    # 稿件摘录与来源正文做同一规范化（去空白）再比对；也按同一数字键（同一完整单位 /
    # 同一比分配对 / 同一完整数字）找依据句。候选依据句取以下三者中各自的第一句：
    #   ① 原样包含摘录（既有口径）；② 规范化后包含摘录；③ 含同一数字键；
    # 任一候选句含不确定性表述 → PARTIAL（FACT_EVIDENCE_UNCERTAIN）。
    # 摘录原样出现在元数据里 → 沿用既有口径（meta）。其余情况一句都定位不到（正文与
    # 已授权标题都没有）→ 同样按「不确定」处理，不得判 VERIFIED。
    if status == FACT_VERIFIED and numeric_hits and evidence_source != "meta":
        key, hit_excerpt = numeric_hits[0]
        sents = _sentences_of(body_text) + _sentences_of(title_text)
        ne = _norm_ws(hit_excerpt)
        cands = [
            next((s for s in sents if hit_excerpt in s), ""),
            next((s for s in sents if ne and ne in _norm_ws(s)), ""),
            next((s for s in sents if _numeric_key_in(key, s)), ""),
        ]
        hosts = [s for s in cands if s]
        # D-051 第 2 项：依据句的每个不确定性表述，稿件句自身都保留了同族表述才不记。
        marker = next((mk for s in hosts for mk in _UNCERTAINTY_MARKERS if mk in s
                       and not _draft_keeps_uncertainty(text, mk, hit_excerpt)), None)
        if marker or not hosts:
            status = FACT_PARTIALLY_VERIFIED
            if marker:
                host = next(s for s in hosts if marker in s)
                reason = (f"依据句含不确定性表述「{marker}」，"
                          "素材本身尚未确定，稿件不得写成确定事实")
                ev = host[:160]
            else:
                reason = f"「{hit_excerpt}」在原文中定位不到依据句，按不确定处理"
                ev = hit_excerpt
            findings.append(_finding(
                "FACT_EVIDENCE_UNCERTAIN", reason, severity=SEVERITY_MAJOR,
                location=location, evidence=ev,
                suggestion="改为「据…报道，疑似…」等保留不确定性的表述，或补出原句",
                basis="§六.8：正文存在不确定信息时必须保留不确定性"))

    return ClaimResult(
        claim_id=claim_id, claim_text=text,
        claim_type=CLAIM_NUMBER if numeric_status else CLAIM_GENERIC,
        source_urls=list(source_urls), source_published_at=source_published_at,
        checked_at=checked_at, verification_status=status,
        confidence=1.0 if status == FACT_VERIFIED else 0.0,
        evidence_excerpt=excerpt, contradiction=contradiction,
        reason=reason, location=location,
        evidence_source=evidence_source,
        evidence_excerpt_sha256=excerpt_sha,
        evidence_url=evidence_url if evidence_source == "news_body" else "",
        evidence_published_at=(evidence_published_at
                               if evidence_source == "news_body" else "")), findings


def _rank(status: str) -> int:
    order = [FACT_CONTRADICTED, FACT_UNSUPPORTED, FACT_UNVERIFIED, FACT_OUTDATED,
             FACT_PARTIALLY_VERIFIED, FACT_VERIFIED, FACT_NOT_APPLICABLE]
    return order.index(status) if status in order else 99


# ------------------------------------------------------------------ §五 语义反转
#: 判定"主张锚定在本次选题上"所需的最短公共片段长度。
#: 4 字是"任意位置"的门槛；3 字只在**片段是选题标题开头**时才认——
#: 中文人名的长度常常就是 3 字（"王曼昱"），一刀切按 4 字会把
#: "王曼昱直落三局夺冠" 与 "王曼昱横扫佐藤瞳夺冠" 判成两件不同的事。
#: 而 2 字太容易撞（"公司""今天""目前"），一律不认。
ANCHOR_MIN_SPAN = 4
ANCHOR_SUBJECT_SPAN = 3


def longest_common_span(a: str, b: str) -> str:
    """最长公共子串（中文没有分隔符，用子串比 substring 级别的重合）。

    只为判断"这两句说的是不是同一件事"，不用于覆盖率打分。
    """
    a, b = a or "", b or ""
    if not a or not b:
        return ""
    best_len, best_end = 0, 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best_len:
                    best_len, best_end = cur[j], i
        prev = cur
    return a[best_end - best_len:best_end] if best_len else ""


def is_anchored(claim: str, topic_text: str) -> bool:
    """主张是否锚定到本次采集的选题（决定 UNSUPPORTED 要不要成立）。

    为什么需要这个判断：正文里会写"这类调整需要循序渐进"这种**通用常识句**，
    它与选题无关，也不该要求选题载荷去"支持"它。把这类句子判成 UNSUPPORTED，
    等于要求模型只能复述选题原文，那不是核验，是禁写。
    但"夺冠/下跌/已实施"这类断言只要与选题相关，就必须有支持。

    判定规则（两条任一成立即算锚定）：
      1. 与选题标题的最长公共片段 ≥ 4 字；
      2. 该片段 ≥ 3 字且**是选题标题的开头**（即主张点名了同一主体）。
    """
    span = longest_common_span(claim, topic_text)
    if len(span) >= ANCHOR_MIN_SPAN:
        return True
    if len(span) >= ANCHOR_SUBJECT_SPAN:
        topic_title = (topic_text or "").split("\n")[0].strip()
        return bool(topic_title) and topic_title.startswith(span)
    return False


def best_matching_sentence(claim: str, evidence_text: str) -> str:
    """从证据里挑出与主张最像的那一句（公共片段最长）。

    为什么必须挑句子而不是拿整段文本做极性判定 —— 实测踩到的真误报：

        标题/首句：依赖项数量减少，安装体积随之下降      （负极）
        正文第 8 句：权限模型调整为按资源粒度控制，配置项相应增加（正极）

    两句讲的是**不同的量**（依赖项 vs 配置项）。拿整段做词级极性比对，
    会判成"语义反转"，于是把一条合格底稿直接 REJECT。
    实测这两句的最长公共片段只有 1 个字符（一个标点），
    而真正的反转样本（"郑钦文中网冲冠" vs "郑钦文成为中网首位本土女单冠军"）
    公共片段是 3 个字符的**主语**。所以"先找对应句、再比极性"能把二者分开。
    """
    best, best_len = "", 0
    for sent in re.split(r"[。！？；\n]", evidence_text or ""):
        s = sent.strip()
        if not s:
            continue
        span = longest_common_span(claim, s)
        if len(span) > best_len:
            best, best_len = s, len(span)
    # 公共片段太短（≤2 字）时视为"证据里没有对应这一主张的句子"
    return best if best_len >= ANCHOR_SUBJECT_SPAN else ""


def apply_semantic_reversal(res: ClaimResult, text: str, evidence_text: str, *,
                            anchored: bool, location: str
                            ) -> List[Finding]:
    """对单条主张跑六类语义反转检测，并把结论写回 ``res``。

    优先级：REVERSAL > AMBIGUOUS > UNSUPPORTED。
    REVERSAL 是 **blocking**（意思反了，发布出去就是假新闻）；
    其余两类是 **major**（转人工），因为词表检测不足以单独否决。

    **检测基准是"证据里与这条主张对应的那一句"**，不是整段证据。
    主张在证据里找不到对应句时，极性比对无从谈起 —— 此时不做 REVERSAL 判定
    （见 ``best_matching_sentence`` 的注释里那条真误报）。
    """
    matched = best_matching_sentence(text, evidence_text) if anchored else ""
    basis_text = matched or (evidence_text if anchored else "")
    hits = semantic_reversal.detect(text, basis_text)
    summary = semantic_reversal.summarize(hits)
    summary["anchored"] = anchored
    summary["detection_evidence"] = (
        "MATCHED_SENTENCE" if matched else
        ("WHOLE_EVIDENCE" if anchored else "NONE_MATCHED"))
    summary["matched_sentence"] = matched[:120]
    summary["claims_checked_on"] = list(semantic_reversal.GROUP_ORDER)
    res.semantic_reversal = summary

    findings: List[Finding] = []
    rev = summary["reversals"]
    amb = summary["ambiguous"]
    uns = summary["unsupported"]

    # 证据里没有对应句 → 不能凭空判"反了"，只能记录
    if rev and not matched:
        summary["reversal_downgraded"] = "NO_MATCHED_SENTENCE"
        rev = []
    if rev:
        detail = "；".join(
            f"{h['label']}：主张「{h['claim_marker']}」vs 证据「{h['evidence_marker']}」"
            for h in rev)
        res.verification_status = FACT_CONTRADICTED
        res.contradiction = detail
        res.confidence = 0.0
        res.reason = f"语义反转（{len(rev)} 类）：{detail}"
        findings.append(_finding(
            "FACT_SEMANTIC_REVERSAL",
            f"主张与来源的语义方向相反：{detail}",
            severity=SEVERITY_BLOCKING, location=location,
            evidence=(rev[0]["claim_marker"] + " / " + rev[0]["evidence_marker"]),
            suggestion="按来源原文改写；来源本身矛盾时转人工，不得自行择一",
            basis="§五：必须识别夺冠/获奖/已发生/已确认/增长/过去事实六类语义反转"))
        return findings

    if amb:
        detail = "；".join(f"{h['label']}：{h['reason']}" for h in amb)
        if res.verification_status in (FACT_VERIFIED, FACT_NOT_APPLICABLE):
            res.verification_status = FACT_UNVERIFIED
        res.reason = res.reason or f"语义极性无法判定：{detail}"
        findings.append(_finding(
            "FACT_SEMANTIC_AMBIGUOUS",
            f"主张或证据的正负极同时出现，无法判定哪一侧成立：{detail}",
            severity=SEVERITY_MAJOR, location=location,
            evidence=str(amb[0].get("evidence_marker") or amb[0].get("claim_marker") or ""),
            suggestion="人工确认该句的准确说法",
            basis="§五：语义方向不明确时不得自动放行"))
        return findings

    if uns:
        detail = "；".join(f"{h['label']}：{h['reason']}" for h in uns)
        if not anchored:
            # 与选题无关的通用句：记录检测结果，但**不据此否决**
            summary["unsupported_downgraded"] = "NOT_ANCHORED"
            return findings
        if res.verification_status in (FACT_VERIFIED,):
            res.verification_status = FACT_UNSUPPORTED
        res.reason = f"证据不支持该主张（{len(uns)} 类）：{detail}"
        findings.append(_finding(
            "FACT_CLAIM_UNSUPPORTED",
            f"主张含强断言，但抓到的证据里找不到依据：{detail}",
            severity=SEVERITY_MAJOR, location=location,
            evidence=str(uns[0]["claim_marker"]),
            suggestion="补可靠来源，或把确定性表述降级为「据公开信息」等限定说法",
            basis="§五：无可靠来源时必须标 UNSUPPORTED，不得自动生成确定性事实"))
    return findings


def _ctx_now(ctx: ReviewContext):
    """取本次审核的参照时钟（``ReviewContext.now``）。

    返回 ``None`` 表示"没注入"——此时 :func:`evaluate_freshness` 会用系统时间，
    与生产行为一致。测试通过注入这个字段把"现在"固定住，结论不随真实日期漂移。
    """
    raw = str(getattr(ctx, "now", "") or "").strip()
    if not raw:
        return None
    from .topic_gate import _parse_ts
    clock = _parse_ts(raw)
    if clock is None:
        # ---- REVISE 时钟 ④ ----
        # 旧实现直接返回 None，与"未注入"不可区分 → 判定器退回系统时间。
        # 抛出去由 _freshness_findings 的 except 转成 FACT_SOURCE_TIME_UNKNOWN
        # （blocking），失败关闭。
        raise ValueError(
            "注入的判定时钟无法解析：{0!r}".format(raw[:60]))
    return clock


#: 中性时效 code → 核验层 code。**只映射、不重算** —— 规则实现只有
#: :func:`content_quality.topic_gate.evaluate_freshness` 一处。
_FACT_FRESHNESS_CODE = {
    "PUBLISHED_INVALID": "FACT_SOURCE_TIME_INVALID",
    "PUBLISHED_FUTURE": "FACT_SOURCE_TIME_FUTURE",
    "PUBLISHED_MIXED_SOURCES": "FACT_SOURCE_DATE_CONFLICT",
}

#: 由核验层负责的时效 code。``PUBLISHED_STALE`` / ``COLLECTED_STALE`` 故意不在其中：
#: 它们依赖"现在"，只应由 ``topic_gate`` 在**写作之前**判定一次（见
#: :data:`FAIL_CLOSED_CODES` 的说明）；在这里再判一次会让同一条内容
#: 随运行时刻得出不同结论，正是本轮要消灭的漂移。
_FACT_FRESHNESS_HANDLED = tuple(_FACT_FRESHNESS_CODE)


def _freshness_findings(topic: Dict[str, Any], ctx: ReviewContext,
                        cfg: ReviewConfig) -> List[Finding]:
    """把共用时效判定器里**属于核验职责**的阻断项转成本层 finding。

    复用 :func:`content_quality.topic_gate.evaluate_freshness`，因此
    "发布时间缺失/格式错误/未来时间"只有一套实现；本函数只做命名映射
    与严重级别套用，不引入第二条时间校验路径。
    """
    from . import topic_gate as tg

    out: List[Finding] = []
    try:
        verdict = tg.evaluate_freshness(
            topic, cfg=cfg, now=_ctx_now(ctx),
            content_type=str(getattr(ctx, "content_type", "") or ""))
    except Exception as exc:                      # pragma: no cover - 判定器异常按阻断
        return [_finding(
            "FACT_SOURCE_TIME_UNKNOWN",
            f"时效判定无法完成（{type(exc).__name__}: {exc}），按无法判断处理",
            severity=SEVERITY_BLOCKING, location="topic.news.published_at",
            evidence="", suggestion="修复载荷后重新采集",
            basis="§六.5：无法判断时效的内容不得放行")]

    for item in verdict.items:
        if item.code not in _FACT_FRESHNESS_HANDLED:
            continue
        code = _FACT_FRESHNESS_CODE[item.code]
        out.append(_finding(
            code, item.message,
            severity=SEVERITY_BLOCKING if item.blocking else SEVERITY_MAJOR,
            location=f"topic.{item.basis_field}",
            evidence=item.evidence,
            suggestion="重新采集原文及其发布时间；多来源冲突需剔除过期/错误来源",
            basis="§六.5 / 选题时效规则：发布时间必须可核验且来源之间不得互相矛盾"))
    return out


def detect_source_contradictions(topic: Dict[str, Any]) -> List[Finding]:
    """来源之间自相矛盾 → 不得由模型自行"择一采信"（§4 第 7 条）。

    现实场景：同一热点的 ``hot_value`` 在榜单接口与详情接口里不一样，
    或两个来源给了不同名次。此时正确做法是转人工，而不是挑一个能圆上的。
    """
    topic = topic or {}
    extra = topic.get("extra") or {}
    findings: List[Finding] = []
    slots = ("hot_value", "rank", "title")
    for key in slots:
        top = topic.get(key)
        nested = extra.get(key) if isinstance(extra, dict) else None
        if top is None or nested is None:
            continue
        if str(top).strip() and str(nested).strip() and str(top).strip() != str(nested).strip():
            findings.append(_finding(
                "FACT_SOURCE_CONTRADICTION",
                f"来源之间对 {key} 的取值不一致：{top!r} vs {nested!r}",
                # V4.2 Phase 1-R：**处置**改为失败关闭（见 ``FAIL_CLOSED_CODES``），
                # 但 ``severity`` 保持 ``MAJOR`` 不动。
                # 为什么不动 severity：``tests/test_content_quality.py::
                # test_v32_conflicting_sources_need_human`` 锁定了"矛盾 → FAIL_CLOSED"
                # 这一 V4.0 安全结论；把它改成 blocking 会让 ``decide()`` 改判 REJECT，
                # 那条既有断言属于本轮不得改动的范围。两条路径都是"淘汰"，
                # 且 ``check()`` 返回的 ``status`` 已经是 ``FAIL``。
                severity=SEVERITY_MAJOR, location="topic",
                evidence=f"{key}: {top} / {nested}",
                suggestion="丢弃该条或重新采集；不得由模型自行择一",
                basis="§4 第 7 条：不得自行消解矛盾事实"))
    findings.extend(detect_merged_body_number_conflicts(topic))
    return findings


#: 这些单位经常出现在日期/时刻里，跨来源取值不同不一定是同一事实冲突。
_CONFLICT_SKIP_UNITS = frozenset({"年", "月", "日", "分", "秒"})
_CLAIM_CONTEXT_RE = re.compile(r"^[\u4e00-\u9fff]{1,6}")


def _numeric_claim_keys(text: str) -> Dict[Tuple[str, str], Set[str]]:
    """从正文抽出 (单位, 随后上下文) → 出现过的数字集合。"""
    grouped: Dict[Tuple[str, str], Set[str]] = {}
    for match in _UNIT_RE.finditer(text or ""):
        number, unit = match.group(1), match.group(2)
        if unit in _CONFLICT_SKIP_UNITS:
            continue
        tail = (text or "")[match.end():]
        ctx_match = _CLAIM_CONTEXT_RE.match(tail)
        context = ctx_match.group(0) if ctx_match else ""
        if not context:
            continue
        grouped.setdefault((unit, context), set()).add(number)
    return grouped


def detect_merged_body_number_conflicts(topic: Dict[str, Any]) -> List[Finding]:
    """跨来源正文对同一「单位+上下文」给出不同数字 → 来源矛盾，失败关闭。

    对应已公布案例 E（例如「2 人受伤」对「9 人受伤」）。只比较
    已通过可用性判定的正文，不比较未获批或有缺陷的来源。
    同一来源内部出现不同数字不在这里报（避免把「2 人受伤、9 人到场」误杀）。
    """
    bodies: List[Tuple[str, str]] = []
    primary = usable_body_text(topic)
    if primary:
        from . import source_registry as sr
        key = str(sr.news_block(topic).get("source_key") or "news")
        bodies.append((key, primary))
    bodies.extend(iter_merged_usable_bodies(topic))
    if len(bodies) < 2:
        return []

    # key -> {source: numbers}
    observed: Dict[Tuple[str, str], Dict[str, Set[str]]] = {}
    for source_key, text in bodies:
        for claim_key, numbers in _numeric_claim_keys(text).items():
            slot = observed.setdefault(claim_key, {})
            slot.setdefault(source_key, set()).update(numbers)

    findings: List[Finding] = []
    for (unit, context), per_source in observed.items():
        if len(per_source) < 2:
            continue
        values = set()
        for nums in per_source.values():
            values.update(nums)
        if len(values) < 2:
            continue
        detail = "；".join(
            f"{src}：{'/'.join(sorted(nums))}{unit}{context}"
            for src, nums in per_source.items()
        )
        findings.append(_finding(
            "FACT_SOURCE_CONTRADICTION",
            f"多个可用来源对「{unit}{context}」给出互相矛盾的数字：{detail}",
            severity=SEVERITY_MAJOR,
            location="topic.merged_sources",
            evidence=detail,
            suggestion="丢弃该条或重新采集；不得由模型自行择一采信",
            basis="§4 第 7 条：不得自行消解矛盾事实；PHASE1-S.3 案例 E"))
    return findings


def _self_circular_finding(topic: Dict[str, Any], ctx: ReviewContext) -> List[Finding]:
    """循环自证检测（§六.7 第 3 道防线，V4.2-B1.2）。

    ``payload.news`` 是自由 JSON，任何代码路径都能往里写。虽然当前只有
    ``cli._news_collect`` 会写，但"只有一条路径"不是**结构保证**，只是当前事实。

    检测方式零成本：把本任务已有的模型输出逐个哈希，与 ``news.content_sha256`` 比对。
    命中即说明"这段所谓原文，其实就是模型自己写的"——拿它当证据属于自证。
    """
    news = topic.get("news") if isinstance(topic, dict) else None
    if not isinstance(news, dict) or not news:
        return []
    target = str(news.get("content_sha256") or "").strip().lower()
    if not target:
        return []

    import hashlib

    draft = getattr(ctx, "draft", None)
    candidates: List[Tuple[str, str]] = []
    text_for_review = ""
    try:
        text_for_review = draft.text_for_review() if draft is not None else ""
    except Exception:                              # pragma: no cover - 草稿异常时不阻塞
        text_for_review = ""
    if text_for_review:
        candidates.append(("draft.text", text_for_review))
    for name in ("title", "body", "summary", "video_caption", "opening"):
        value = getattr(draft, name, "") if draft is not None else ""
        if isinstance(value, str) and value.strip():
            candidates.append((f"draft.{name}", value))
    for i, para in enumerate(getattr(ctx, "paragraphs", lambda: [])() or []):
        if isinstance(para, str) and para.strip():
            candidates.append((f"draft.body#{i + 1}", para))

    news_body = str(news.get("content") or "")
    for label, value in candidates:
        if hashlib.sha256(value.encode("utf-8")).hexdigest() == target:
            return [_finding(
                "FACT_SELF_CIRCULAR",
                f"原文正文的哈希与本任务模型输出（{label}）完全相同："
                "这份所谓证据就是模型自己写的，不得用于证明自己的结论",
                severity=SEVERITY_BLOCKING,
                location="topic.news.content_sha256",
                evidence=f"content_sha256={target[:16]}… 命中 {label}",
                suggestion="正文必须来自采集器抓取；出现自证说明载荷被写入过非采集内容",
                basis="§六.7：模型不得用自己生成的内容证明自己的结论")]
    if news_body and hashlib.sha256(news_body.encode("utf-8")).hexdigest() != target:
        # 声明哈希与正文不符：不是自证，但"这段正文是不是当时抓到的那段"已经无法回答。
        # V4.2 Phase 1-R：由"留痕"改为**阻断** —— 改写稿件无法修好哈希脱钩，
        # 把它降级成交给自动修订等于让一套不可证明的素材继续往前走。
        return [_finding(
            "FACT_EVIDENCE_HASH_MISMATCH",
            "news.content_sha256 与 news.content 实算哈希不一致："
            "无法证明这段正文就是采集时抓到的那段",
            severity=SEVERITY_BLOCKING,
            location="topic.news.content_sha256",
            evidence=f"声明={target[:16]}… 实算={hashlib.sha256(news_body.encode('utf-8')).hexdigest()[:16]}…",
            suggestion="重新采集该条目；正文与哈希脱钩的素材不得作为依据",
            basis="§六.1：正文必须可追溯到原始素材")]
    return []


def check(ctx: ReviewContext, *, config: Optional[ReviewConfig] = None,
          checked_at: str = "") -> CheckResult:
    """执行 §4 事实核验，返回 claim 级结果。"""
    cfg = config or ctx.config or ReviewConfig()
    topic = ctx.topic or {}
    from . import source_registry as sr

    news = sr.news_block(topic)
    meta_text = build_meta_evidence_text(topic)
    body_text = evidence_body_text(topic)
    # D-045：白名单（数字）与上下文（锚定/语义反转/引语）分开取文本
    evidence_text = build_context_text(topic)
    whitelist_text = build_evidence_text(topic)
    allowed = allowed_numbers(whitelist_text)
    unit_pairs = allowed_unit_pairs(whitelist_text)
    score_pairs = allowed_score_pairs(whitelist_text)
    policy = evidence_policy(topic)

    source_urls = [str(topic.get("source_url") or "")]
    source_urls = [u for u in source_urls if u]

    # ---- F-01 修复（V4.2-B1.2）----
    # 旧实现：``published = topic["collected_at"]`` —— 把"我们抓它的时刻"
    # 当成"来源发布的时刻"写进每条 claim 的证据元数据。
    #
    # 新实现：只取 ``news.published_at``。缺失就是空串。
    # **绝不回退到 collected_at**：宁可让每条 claim 都带一条
    # ``FACT_SOURCE_TIME_MISSING``，也不写一个看起来更"完整"的假值。
    published = str(news.get("published_at") or "") if news else ""
    publish_date = publish_date_of(topic) if news else None
    publisher_known = bool(published) and str(news.get("published_at_status") or "") == "OK"
    evidence_url = str(news.get("original_url") or "") if news else ""

    results: List[ClaimResult] = []
    findings: List[Finding] = []

    # ---- ③ 正文不可用 / ⑤ 时间字段不可用：先判，再谈 claim ----
    # 顺序很关键。旧实现先 ``extract_claims``，取不到断言就直接
    # ``CHECK_NOT_APPLICABLE`` 早退；而 ``decide()`` 对 NOT_APPLICABLE
    # 视为"无事发生"。于是「正文没抓到 + 稿件里没有数字」比「正文完好」
    # 更容易通过 —— 证据越糟越安全，是反向激励。现在先把证据本身的
    # 缺陷记下来，早退分支必须把它们带出去。
    body_ok, body_reason = sr.body_usable_as_evidence(topic)
    if news and not body_ok and body_reason.startswith(_BODY_DEFECT_PREFIXES):
        findings.append(_finding(
            "FACT_BODY_NOT_USABLE",
            f"正文不能作为证据：{body_reason}",
            severity=SEVERITY_BLOCKING, location="topic.news.content",
            evidence=f"content_status={news.get('content_status') or '(空)'} / "
                     f"published_at_status={news.get('published_at_status') or '(空)'} / "
                     f"content_len={len(str(news.get('content') or ''))}",
            suggestion="重新采集正文与原文发布时间；缺失期间不得生成内容",
            basis="指令五第 3 项：正文不可用必须自动阻断正常写作"))

    findings.extend(_freshness_findings(topic, ctx, cfg))

    claims = extract_claims(ctx)
    if not claims:
        escalated0 = [f for f in findings if f.code in FAIL_CLOSED_CODES]
        data0 = {"reason": "正文中没有可核验的具体断言（无数字/日期/引语）",
                 "allowed_numbers_count": len(allowed),
                 "evidence_policy": policy,
                 "body_usable": body_ok,
                 "body_unusable_reason": body_reason}
        if escalated0:
            # 没有断言 ≠ 没问题。证据本身不合格时，这里就是终点。
            data0["reason"] = ("正文中没有可核验断言，但证据本身不合格，"
                               "按失败关闭处理")
            data0["fail_closed"] = sorted({f.code for f in escalated0})
            return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                               findings=findings, data=data0,
                               checked_at=checked_at)
        return CheckResult(
            checker=CHECKER, status=CHECK_NOT_APPLICABLE,
            findings=findings, data=data0, checked_at=checked_at)

    # 先查来源之间是否互相矛盾（这类问题不能靠"看正文"发现）
    contradictions = detect_source_contradictions(topic)
    findings.extend(contradictions)

    # §六.7：模型不得自证
    findings.extend(_self_circular_finding(topic, ctx))

    # S.3：merged 正文若声明哈希与实算不符，不得只是静默剔除（否则核验深度下降）。
    for entry in topic.get("merged_sources") or []:
        if not isinstance(entry, dict):
            continue
        _ok, reason = sr.merged_body_usable_as_evidence(entry)
        if str(reason).startswith("content_sha256_mismatch"):
            findings.append(_finding(
                "FACT_EVIDENCE_HASH_MISMATCH",
                "merged 来源的 content_sha256 与正文实算哈希不一致："
                "无法证明这段正文就是采集时抓到的那段",
                severity=SEVERITY_BLOCKING,
                location="topic.merged_sources.content_sha256",
                evidence=(f"source_key={entry.get('source_key') or '(空)'} / "
                          f"{reason}"),
                suggestion="重新采集该来源；正文与哈希脱钩的素材不得作为依据",
                basis="§六.1：正文必须可追溯到原始素材"))

    # §六.5：采集时间不得替代发布时间。只在"确实是新闻任务"时要求来源时间——
    # 热榜条目的结构里就没有发布时间字段，对它要求这一点属于误杀。
    if news and not publisher_known:
        findings.append(_finding(
            "FACT_SOURCE_TIME_MISSING",
            "原文发布时间缺失或不可用：无法判断该断言是在事件之后才出现的",
            severity=SEVERITY_MAJOR, location="topic.news.published_at",
            evidence=f"published_at={published or '(空)'} / "
                     f"status={news.get('published_at_status') or '(空)'}",
            suggestion="重新采集原文发布时间；不得用采集时间代替",
            basis="§六.5：采集时间不得替代原文发布时间"))

    #: §五 语义反转的比对基准 = 采集器原始载荷 + 选题标题。热榜只负责"发现话题"，
    #: 真正能当证据的只有原始载荷；这里不引入任何模型的二次生成内容。
    topic_text = evidence_text

    for i, c in enumerate(claims, start=1):
        res, fs = verify_claim(
            c.text, location=c.location, evidence_text=evidence_text,
            allowed=allowed, source_urls=source_urls,
            source_published_at=published, checked_at=checked_at,
            meta_text=meta_text, body_text=body_text,
            evidence_url=evidence_url, evidence_published_at=published,
            publish_date=publish_date,
            unit_pairs=unit_pairs, score_pairs=score_pairs,
            title_text="\n".join(granted_title_texts(topic)))
        res.claim_id = f"c{i:03d}"

        # §六.7 加固：即使哈希没对上，只要模型输出的文本**整体**出现在正文里
        # 且正文与本任务输出高度重合，也不能当作外部证据（见 _self_circular_finding
        # 的注释：那条只抓"整段相同"，这条抓"逐句搬运"）。
        # §五：字符覆盖率之外的独立一层。**不取代**上面的核验，而是叠加。
        fs.extend(apply_semantic_reversal(
            res, c.text, topic_text,
            anchored=is_anchored(c.text, topic_text), location=c.location))

        # ---- 放宽的对价（FACT_CHECK §四.1）----
        # 正文数字进入 allowed_numbers 是**放宽**。对价是：一旦这条断言被判定为
        # VERIFIED 且依据来自正文，就必须能指出**是哪一句**。
        # "说它在正文里，但指不出是哪一句"等同于没有依据。
        if (res.verification_status == FACT_VERIFIED
                and res.evidence_source == "news_body"
                and (not res.evidence_excerpt or not res.evidence_excerpt_sha256)):
            res.verification_status = FACT_UNVERIFIED
            res.confidence = 0.0
            fs.append(_finding(
                "FACT_EVIDENCE_UNLOCATED",
                "该断言声称依据来自原文正文，但无法定位到具体句子",
                severity=SEVERITY_BLOCKING, location=c.location,
                evidence=res.claim_text[:160],
                suggestion="补出正文中的原句；做不到就删掉该断言",
                basis="§六.1：正文是待核验材料，必须能追溯到具体语句"))

        results.append(res)
        findings.extend(fs)

    semantic_counts = Counter(
        (r.semantic_reversal or {}).get("verdict") for r in results)

    # 模型自报 evidence 为 UNVERIFIED 的，必须显式记录（不得被忽略）
    for i, item in enumerate(getattr(ctx.draft, "facts", []) or []):
        if not isinstance(item, dict):
            continue
        ev = str(item.get("evidence") or "").strip()
        if ev.upper() in ("UNVERIFIED", "N/A", "无", "待核实"):
            findings.append(_finding(
                "FACT_MODEL_SELF_UNVERIFIED",
                f"模型自报 facts#{i + 1} 的依据为「{ev}」，等同于未核实",
                severity=SEVERITY_MAJOR, location=f"facts#{i + 1}",
                evidence=str(item.get("claim") or "")[:120],
                suggestion="删除该事实陈述，或补可核验依据",
                basis="§4：模型自报依据不是外部证据"))

    blocking = [f for f in findings if f.blocks_release]
    major = [f for f in findings if f.severity == SEVERITY_MAJOR]
    #: 失败关闭清单命中项。与 ``blocking`` 分开记，报告里才能区分
    #: "本来就判 blocking" 与 "本轮把它从 NEEDS_REVIEW 升级成阻断"。
    escalated = [f for f in findings if f.code in FAIL_CLOSED_CODES]
    data = {
        "claims": [r.to_dict() for r in results],
        "claim_count": len(results),
        "verified": sum(1 for r in results if r.verification_status == FACT_VERIFIED),
        "unverified": sum(1 for r in results
                          if r.verification_status in (FACT_UNVERIFIED,)),
        "unsupported": sum(1 for r in results
                           if r.verification_status == FACT_UNSUPPORTED),
        "partially": sum(1 for r in results
                         if r.verification_status == FACT_PARTIALLY_VERIFIED),
        "semantic_reversal_summary": dict(semantic_counts),
        "semantic_reversal_verdicts": sorted(
            k for k in semantic_counts if k),
        "evidence_basis": "collector_payload_only",
        "evidence_policy": policy,
        "allowed_numbers_count": len(allowed),
        "body_evidence_used": bool(body_text),
        "body_usable": body_ok,
        "body_unusable_reason": body_reason,
        "claims_evidenced_by": {
            "news_body": sum(1 for r in results if r.evidence_source == "news_body"),
            "meta": sum(1 for r in results if r.evidence_source == "meta"),
            "unlocated": sum(1 for r in results if not r.evidence_source),
        },
        "offline": not bool(getattr(cfg, "network_verification", False)),
        "fail_closed_codes": sorted({f.code for f in escalated}),
        "fail_closed_rules_version": "phase1r-1",
        "note": ("离线核验：VERIFIED 表示与采集载荷一致，不等于客观真实；"
                 "UNSUPPORTED 表示证据里找不到支持，不等于断言为假"),
    }
    # V4.2 Phase 1-R：处置与分级解耦。清单内任一 code 命中 → FAIL，
    # 不再存在"停在 NEEDS_REVIEW 等一个不存在的人"这条路径。
    if blocking or escalated:
        return CheckResult(checker=CHECKER, status=CHECK_FAIL,
                           findings=findings, data=data, checked_at=checked_at)
    if major:
        return CheckResult(checker=CHECKER, status=CHECK_NEEDS_REVIEW,
                           findings=findings, data=data, checked_at=checked_at)
    return CheckResult(checker=CHECKER, status=CHECK_PASS,
                       findings=findings, data=data, checked_at=checked_at)


__all__ = ["check", "extract_claims", "build_evidence_text", "build_context_text",
           "CLAIM_UNITS", "CLAIM_UNIT_RE", "SCORE_RE",
           "allowed_unit_pairs", "allowed_score_pairs", "specific_claim_evidenced",
           "granted_title_texts", "allowed_numbers",
           "verify_claim", "apply_semantic_reversal", "is_anchored",
           "longest_common_span", "CHECKER",
           # V4.2-B1.2
           "usable_body_text", "evidence_body_text", "build_meta_evidence_text",
           "iter_merged_usable_bodies", "evidence_policy",
           # V4.2 Phase 1-R（修复二）：失败关闭清单
           "FAIL_CLOSED_CODES", "detect_source_contradictions",
           "detect_merged_body_number_conflicts"]
