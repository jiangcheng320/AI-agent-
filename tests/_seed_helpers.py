"""测试辅助：为任务预置一条合规的选题审核 PASS 记录（V4.1.2 / F-01）。

为什么要有这个文件
------------------
V4.1.2 之后，``COLLECTED → SELECTED`` 必须有 ``topic_reviews`` 里的 PASS 记录，
否则 ``TaskQueue.update_status`` 抛 ``TopicReviewBlocked``。这是刻意的安全约束，
不是 bug。

调度 / 状态机 / 报表 / 流水线这些测试关心的是**别的行为**（配额、恢复、统计口径…），
它们需要一个"已通过选题审核"的前置条件。因此统一在这里预置。

**这里只写记录，不改任何规则。** 规则本身（URL 校验、公共事件核实、
adapter_key 判定）的正确性由 ``tests/test_v412_topic_gate.py`` 用真实
``screen_topic`` 覆盖，不经过这个辅助函数。
"""
from __future__ import annotations

def _ago(days: float) -> str:
    """相对当前时刻的 ISO 时间戳。

    夹具里写死日期的后果是"测试会随真实日期腐烂"：补丁后 ``pass_is_current``
    会重算时效，写死的 ``collected_at`` 一旦超过 7 天窗口，整条流水线在夹具层
    就被判过期 —— 表现为与代码无关的批量转红。所以统一改成相对时间。
    """
    from datetime import datetime, timedelta

    from ttauto.timeutil import get_tz, to_iso

    return to_iso(datetime.now(get_tz("Asia/Shanghai")) - timedelta(days=days))

TRUSTED_SOURCE = "douyin_billboard_word"
TRUSTED_ADAPTER = "douyin_billboard"
TRUSTED_URL = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"


def write_topic_pass(queue, task, *, checked_at=None):
    """写入一条与 ``task`` 当前内容匹配的 PASS 记录。"""
    from ttauto.queue import topic_review

    payload = getattr(task, "payload", None) or {}
    record = {
        "task_id": task.task_id,
        "status": "PASS",
        "passed": True,
        "findings": [],
        "finding_codes": [],
        "high_risk": False,
        "high_risk_categories": [],
        "source_status": "PASS",
        "ruleset_version": topic_review.current_ruleset_version(),
        "task_fingerprint": topic_review.topic_fingerprint(task),
        "checked_at": checked_at if checked_at is not None else _ago(0.1),
        "adapter_key": str(payload.get("adapter_key") or ""),
        "checker": "test_seed",
        "error": "",
    }
    queue.save_topic_review(record)
    return record


def collection_payload(*, title, hot=1_000_000, rank=1):
    """一条"看起来像真采集"的 payload，便于让 topic_gate 判 PASS。"""
    from ttauto.timeutil import now_iso

    return {
        "title": title,
        "source": TRUSTED_SOURCE,
        "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL,
        "hot_value": hot,
        "rank": rank,
        "collected_at": now_iso("Asia/Shanghai"),
        "extra": {},
    }


__all__ = ["write_topic_pass", "collection_payload", "seed_official_notice",
           "TRUSTED_SOURCE", "TRUSTED_ADAPTER", "TRUSTED_URL"]


#: 官方通报样本的默认链接（真实域名结构，但**不指向任何具体真实页面**，
#: 避免把测试断言绑在会变的真实 URL 上）
CCDI_SAMPLE_URL = ("https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/"
                   "t20261101_519869.html")


def seed_official_notice(queue, *, title, entity=None, role="",
                         url=CCDI_SAMPLE_URL,
                         published_at=_ago(2.0),
                         excerpt=None, adapter_key="ccdi_notice",
                         official_source="中央纪委国家监委网站"):
    """往证据库塞一条**模拟**官方通报（明确标记为测试数据）。

    ``entity`` 不传时从标题里抽（与真实入库路径一致）。
    这里的样本都是**人工构造的模拟数据**，不代表任何真实案件。
    """
    from content_quality import evidence_linkage as el

    if entity is None:
        found = el.extract_identities(title)
        entity = found[0].name if found else ""
        role = role or (found[0].role if found else "")
    if excerpt is None:
        excerpt = f"中央纪委国家监委网站讯 {title}。（测试样本）"

    claim = el.classify_claim(title)
    record = {
        "event_id": el.event_id_for(adapter_key, url),
        "adapter_key": adapter_key,
        "source_host": "ccdi.gov.cn",
        "official_source": official_source,
        "source_url": url,
        "official_source_url": url,
        "title": title,
        "published_at": published_at,
        "collected_at": _ago(0.1),
        "excerpt": excerpt,
        "evidence_excerpt": excerpt,
        "involved_entity": entity,
        "involved_role": role,
        "claim": "、".join(claim.terms),
        "claim_code": claim.code,
        "detail_status": "OK",
        "fingerprint": "",
    }
    record["fingerprint"] = el.notice_fingerprint(record)
    queue.save_official_notice(record)
    return record
