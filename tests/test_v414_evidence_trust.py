"""V4.1.4 / P0-2：统一可信证据入口的注入攻击回归。

## 打的是什么

V4.1.3.1 审计确认的伪造链路：

```python
ctx.extra["official_evidence"] = [{
    "event_id": "...", "adapter_key": "ccdi_notice",
    "official_source_url": "https://evil.example/fake.html",
    "title": "某省属企业原董事长张三接受纪律审查和监察调查",
    "evidence_excerpt": "...", "involved_entity": "张三",
}]
# → _collect_notices() 原样并入 → _verify_one() 不校验 hostname → VERIFIED → PASS
```

也就是说，**证据可以完全由调用方塞进来**，与数据库无关。

## 现在的三道门

1. 结构校验：来源已注册、主机名逐适配器白名单、`event_id`/`fingerprint` 自洽；
2. 进程内 HMAC 封签：只有 :func:`ttauto.queue.evidence.attach_to_topic`
   对**库里的记录**盖章；
3. 检查器只接受带有效封签的记录。

本文件同时锁住一条容易退化的东西：**审核层域名表不得包含泛域 ``gov.cn``**。
"""
from __future__ import annotations

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from content_quality import public_event_checker as pec
from content_quality.models import ReviewContext
from ttauto.queue import evidence as ev

from _seed_helpers import CCDI_SAMPLE_URL, seed_official_notice

# ====================================================================
# 工具
# ====================================================================
#: 故意放在**真实官方域名下**的一条假路径——这是最强的伪造形态：
#: 主机名合法、结构自洽，只有封签能把它和"库里查出来的"区分开。
FORGED_URL = "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_999999.html"
OFF_DOMAIN_URL = "https://evil.example/fake.html"


def _fake_notice(*, title="某省属企业原董事长张三接受纪律审查和监察调查",
                 url=FORGED_URL, adapter_key="ccdi_notice",
                 excerpt="某省属企业原董事长张三涉嫌严重违纪违法，目前正接受纪律审查和监察调查。",
                 entity="张三", published_at="2026-10-31T17:30:00+08:00"):
    """造一条**结构完全自洽**的假通报。

    刻意把 event_id 和 fingerprint 都算对——用来证明"只靠结构校验挡不住
    照着结构造记录的人"，真正的防线是封签与回库重读。
    """
    record = {
        "event_id": el.event_id_for(adapter_key, url),
        "adapter_key": adapter_key,
        "source_host": "",
        "official_source": "中央纪委国家监委网站",
        "source_url": url,
        "official_source_url": url,
        "title": title,
        "published_at": published_at,
        "collected_at": "2026-11-02T00:00:00+08:00",
        "excerpt": excerpt,
        "evidence_excerpt": excerpt,
        "involved_entity": entity,
        "involved_role": "原董事长",
        "claim": "接受纪律审查和监察调查",
        "claim_code": "under_investigation",
        "detail_status": "OK",
        "fingerprint": "",
    }
    record["fingerprint"] = el.notice_fingerprint(record)
    return record


def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)


def _ctx(title, body, *, extra=None, url=""):
    extra = dict(extra or {})
    return ReviewContext(
        content_id="c-v414", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": url, "extra": dict(extra)},
        extra=dict(extra),
    )


DEFAMATION_TITLE = "某省属企业原董事长张三被查"
DEFAMATION_BODY = "某省属企业原董事长张三已被带走接受调查。"


# ====================================================================
# A. 域名白名单：泛域 gov.cn 必须失效
# ====================================================================
@pytest.mark.parametrize("url", [
    "https://notccdi.gov.cn/a.html",      # 审计实测旧实现判 True
    "https://fake.abc.gov.cn/a.html",     # 审计实测旧实现判 True
    "https://gov.cn/a.html",
    "https://evil.example/fake.html",
    "https://ccdi.gov.cn.evil.example/a.html",
])
def test_generic_gov_cn_and_lookalikes_are_not_official(url):
    assert pec.is_official_url(url) is False


@pytest.mark.parametrize("url", [
    "https://notccdi.gov.cn/a.html",
    "https://fake.abc.gov.cn/a.html",
    "https://weibo.com/1234",
])
def test_structure_check_rejects_off_domain_url(url):
    ok, reason = trust.validate_notice(_fake_notice(url=url))
    assert not ok and "官方域名" in reason


@pytest.mark.parametrize("url", [
    "https://www.ccdi.gov.cn/scdcn/zggb/zjsc/202611/t20261101_1.html",
    "https://ccdi.gov.cn/x",
    "https://www.spp.gov.cn/x",
    "https://www.court.gov.cn/x",
])
def test_registered_specific_domains_still_official(url):
    assert pec.is_official_url(url) is True


def test_reviewer_domain_table_has_no_generic_suffix():
    assert "gov.cn" not in trust.OFFICIAL_DOMAINS
    # 采集层适配器声明过的域名必须都在审核层白名单里，否则"采到了却核不了"
    assert set(trust.registry_domains()) <= set(trust.OFFICIAL_DOMAINS)


# ====================================================================
# B. 结构校验
# ====================================================================
def test_structurally_valid_record_passes_structure_check():
    ok, reason = trust.validate_notice(_fake_notice())
    assert ok, reason


@pytest.mark.parametrize("mutate,expect", [
    (lambda r: r.update(adapter_key="totally_unknown"), "不是已登记的官方来源"),
    (lambda r: r.update(adapter_key=""), "缺少 adapter_key"),
    (lambda r: r.update(title=""), "缺少通报标题"),
    (lambda r: r.update(detail_url="https://evil.example/d.html"), "详情链接主机名"),
])
def test_structure_check_rejects_source_identity_problems(mutate, expect):
    record = _fake_notice()
    mutate(record)
    ok, reason = trust.validate_notice(record)
    assert not ok
    assert expect in reason


def test_structure_check_rejects_forged_event_id():
    record = _fake_notice()
    record["event_id"] = "ev-" + "0" * 20
    ok, reason = trust.validate_notice(record)
    assert not ok and "event_id" in reason


def test_structure_check_rejects_tampered_fingerprint():
    record = _fake_notice()
    record["fingerprint"] = "0" * 64
    ok, reason = trust.validate_notice(record)
    assert not ok and "指纹" in reason


def test_structure_check_rejects_changed_title_after_fingerprint():
    """先算好指纹，再改标题 —— 指纹必须对不上。"""
    record = _fake_notice()
    record["title"] = "某省属企业原董事长张三被双开"
    ok, reason = trust.validate_notice(record)
    assert not ok and "指纹" in reason


# ====================================================================
# C. 封签
# ====================================================================
def test_sealed_record_is_trusted():
    sealed = trust.seal_record(_fake_notice())
    ok, reason = trust.is_trusted(sealed)
    assert ok, reason


def test_unsealed_record_is_not_trusted():
    ok, reason = trust.is_trusted(_fake_notice())
    assert not ok and "封签" in reason


def test_tampering_after_sealing_breaks_the_seal():
    sealed = trust.seal_record(_fake_notice())
    sealed["evidence_excerpt"] = "改过的原文摘录"
    ok, _ = trust.is_trusted(sealed)
    assert not ok


def test_random_seal_is_rejected():
    sealed = trust.seal_record(_fake_notice())
    sealed[trust.SEAL_KEY] = "f" * 64
    ok, _ = trust.is_trusted(sealed)
    assert not ok


# ====================================================================
# D. 注入攻击端到端
# ====================================================================
def test_payload_injection_cannot_pass_the_gate():
    """结构完全合法的伪造记录，只要没封签就进不了判定。"""
    ctx = _ctx(DEFAMATION_TITLE, DEFAMATION_BODY,
               extra={"official_evidence": [_fake_notice()]})
    res = pec.check(ctx)
    assert res.status != "PASS"
    assert res.data["evidence_result"] != el.RESULT_VERIFIED
    assert res.data["evidence_trusted_count"] == 0
    assert res.data["evidence_rejected_count"] == 1
    assert "封签" in res.data["evidence_rejected"][0]["reason"]


def test_payload_injection_with_off_domain_url_is_rejected():
    forged = _fake_notice(url="https://weibo.com/1234")
    ctx = _ctx(DEFAMATION_TITLE, DEFAMATION_BODY,
               extra={"official_evidence": [forged]})
    res = pec.check(ctx)
    assert res.status != "PASS"
    assert res.data["evidence_trusted_count"] == 0


def test_assess_topic_also_rejects_injected_evidence():
    """选题阶段走的是同一个 _collect_notices，不能这边松那边紧。"""
    topic = {"title": DEFAMATION_TITLE, "source_url": "",
             "extra": {"official_evidence": [_fake_notice()]}}
    findings = pec.assess_topic(topic)
    assert findings, "注入的假证据不得让选题通过"
    assert all(f.severity == "blocking" for f in findings)


def test_attach_to_topic_overwrites_preexisting_forged_list(queue):
    """topic 里already 存在的伪造列表必须被覆盖，而不是"注入失败就留着"。"""
    topic = {"title": DEFAMATION_TITLE, "source_url": "",
             "extra": {"official_evidence": [_fake_notice()]}}
    out = ev.attach_to_topic(queue, topic)
    assert out["extra"][ev.EVIDENCE_KEY] == []
    assert out["extra"][ev.EVIDENCE_REJECTED_KEY] == []


def test_attach_to_topic_returns_db_row_not_caller_content(queue):
    """同一个 event_id，调用方改写标题/摘录也不生效——以库里那份为准。"""
    seed_official_notice(queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
                         entity="张三")
    topic = {"title": DEFAMATION_TITLE, "source_url": "", "extra": {}}
    out = ev.attach_to_topic(queue, topic)

    trusted = out["extra"][ev.EVIDENCE_KEY]
    assert len(trusted) == 1
    assert trusted[0]["title"] == "某省属企业原董事长张三接受纪律审查和监察调查"
    assert trust.is_trusted(trusted[0])[0]


def test_direct_db_write_from_non_official_host_is_rejected(queue):
    """P0-3：直写 ``official_notices`` 塞一条转载站记录 —— **写入这一步就被拒**。

    V4.1.4 之前这条记录能进库，只是走到可信入口时才被主机名拦下。现在
    ``save_official_notice()`` 本身就是最后一道闸门，绕不过去。
    """
    from ttauto.queue.store import EvidenceWriteRefused

    with pytest.raises(EvidenceWriteRefused):
        seed_official_notice(
            queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
            entity="张三", url="https://weibo.com/abc123")

    assert queue.list_official_notices(limit=50) == []
    topic = {"title": DEFAMATION_TITLE, "source_url": "", "extra": {}}
    out = ev.attach_to_topic(queue, topic)
    assert out["extra"][ev.EVIDENCE_KEY] == []


def test_direct_write_with_forged_event_id_is_rejected(queue):
    """event_id 必须由 adapter_key + 链接决定，不能自己编一个。"""
    from content_quality import evidence_linkage as el
    from ttauto.queue.store import EvidenceWriteRefused

    record = _fake_notice()
    record["event_id"] = el.event_id_for("ccdi_notice", "https://www.ccdi.gov.cn/other")
    with pytest.raises(EvidenceWriteRefused):
        queue.save_official_notice(record)


def test_direct_write_with_unregistered_adapter_is_rejected(queue):
    from ttauto.queue.store import EvidenceWriteRefused

    record = _fake_notice(adapter_key="my_own_adapter")
    with pytest.raises(EvidenceWriteRefused):
        queue.save_official_notice(record)


def test_verified_evidence_row_requires_official_source(queue):
    """往 official_evidence 塞一条 VERIFIED 也必须满足结构前提。"""
    from ttauto.queue.store import EvidenceWriteRefused

    base = {
        "evidence_id": "oe-" + "a" * 20,
        "event_id": "",
        "task_id": "t-1",
        "content_type": "topic",
        "verification_result": "VERIFIED",
        "content_fingerprint": "b" * 64,
        "official_source_url": "",
    }
    with pytest.raises(EvidenceWriteRefused):        # 缺 event_id / 链接
        queue.save_official_evidence(base)

    bad_url = dict(base, event_id="ev-1",
                   official_source_url="https://weibo.com/x")
    with pytest.raises(EvidenceWriteRefused):        # 链接不在官方域名
        queue.save_official_evidence(bad_url)

    with pytest.raises(EvidenceWriteRefused):        # 结论不在枚举里
        queue.save_official_evidence(dict(base, verification_result="PROBABLY_FINE"))

    with pytest.raises(EvidenceWriteRefused):        # 指纹不是 SHA-256
        queue.save_official_evidence(dict(base, content_fingerprint="short"))

    # 满足全部前提时可以写入
    ok = dict(base, event_id="ev-1",
              official_source_url="https://www.ccdi.gov.cn/x")
    queue.save_official_evidence(ok)
    assert queue.list_official_evidence(result="VERIFIED")


def test_verify_drops_forged_candidates(queue):
    """verify() 也走同一入口：伪造候选不参与判定，且如实记录被拒原因。"""
    payload = ev.verify(queue, DEFAMATION_TITLE, notices=[_fake_notice()])
    assert payload["result"] != el.RESULT_VERIFIED
    assert payload["rejected"], "被拒的候选必须留下记录"


# ====================================================================
# E. 正规链路不能被一起打死
# ====================================================================
def test_legit_chain_still_reaches_verified(queue):
    """根内直连（库里查 + 盖章 + 检查器）时，逐项比对仍然判 VERIFIED。"""
    seed_official_notice(queue, title="某省属企业原董事长张三接受纪律审查和监察调查",
                         entity="张三")
    topic = ev.attach_to_topic(queue, {"title": DEFAMATION_TITLE,
                                       "source_url": "", "extra": {}})
    ctx = _ctx(DEFAMATION_TITLE, DEFAMATION_BODY, extra=topic["extra"])
    res = pec.check(ctx)

    assert res.data["evidence_trusted_count"] == 1
    assert res.data["evidence_result"] == el.RESULT_VERIFIED
