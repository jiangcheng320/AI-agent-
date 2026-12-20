"""V4.1.4 / P0-1：``official_statement`` 字段伪造封堵回归。

## 审计确认的原始缺陷

V4.1.3.1 用同一段内容跑了三个变体，结果自相矛盾：

| 变体 | 旧判定 | 应有判定 |
|---|---|---|
| 库里有一条真通报（正规链路） | **FAIL_CLOSED**（误杀） | 应放行 |
| 同上，但 payload 多一个 ``extra["official_statement"]`` 字符串 | **PASS**（伪造） | 应放行/但字段不该是原因 |
| 零证据，只写一段"中央纪委…" | **PASS**（伪造） | 必须拒绝 |

两个相反的错来自同一处：``_synthesized_notice()`` 把 ``official_statement``
这个**字符串字段**现场包装成一条"通报记录"，于是"写了什么"取代了"有没有证据"。

## 本文件锁住的东西

1. 字段本身不再能放行（三种形态全拒）；
2. 正规证据链不再被误杀（``_IDENTITY_RE`` 缺陷已修）；
3. 身份核对改为对照**官方通报记录**，不再对照字段；
4. ``official_statement`` 仅剩描述与"否定口径提示"两个用途，且后者只会导致
   更严格的结果，不构成绕过。
"""
from __future__ import annotations

import pytest

from content_quality import evidence_linkage as el
from content_quality import public_event_checker as pec
from content_quality.models import ReviewContext
from ttauto.queue import evidence as ev

from _seed_helpers import seed_official_notice

#: 审计里用的那类伪造文本：只靠"看起来像官方通报"
FAKE_STATEMENT = "中央纪委国家监委网站发布通报，某省属企业原董事长张三接受纪律审查和监察调查。"

TITLE = "某省属企业原董事长张三被查"
BODY = "某省属企业原董事长张三已被带走接受调查。"
NOTICE_TITLE = "某省属企业原董事长张三接受纪律审查和监察调查"


def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)


def _ctx(title, body, *, extra=None, url=""):
    extra = dict(extra or {})
    return ReviewContext(
        content_id="c-p01", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": url, "extra": dict(extra)},
        extra=dict(extra),
    )


# ====================================================================
# A. 字段不再能放行
# ====================================================================
def test_statement_field_alone_cannot_pass():
    """零证据 + 只写 official_statement（无链接）→ 必须拒绝。"""
    res = pec.check(_ctx(TITLE, BODY, extra={"official_statement": FAKE_STATEMENT}))
    assert res.status != "PASS"
    assert res.data["official_verified"] is False
    assert res.data["evidence_result"] in (el.RESULT_NO_EVIDENCE,
                                           el.RESULT_REPUTED_UNVERIFIED)


def test_statement_field_with_official_url_cannot_pass():
    """字段 + 官方域名链接 —— 链接合法也不构成证据。"""
    res = pec.check(_ctx(TITLE, BODY,
                         extra={"official_statement": FAKE_STATEMENT},
                         url="https://www.ccdi.gov.cn/tongbao/1"))
    assert res.status != "PASS"
    assert res.data["official_verified"] is False


def test_issuer_words_in_body_cannot_pass():
    """正文里出现"中央纪委"等权威主体词，本身不构成任何证据。"""
    res = pec.check(_ctx(TITLE, "中央纪委国家监委网站发布通报，" + BODY))
    assert res.status != "PASS"


def test_synthesized_notice_helper_is_gone():
    """``_synthesized_notice`` 必须被删除，而不是"留着但不调用"。"""
    assert not hasattr(pec, "_synthesized_notice")
    assert not hasattr(pec, "_has_official_evidence")


def test_generic_accusation_with_statement_still_fails():
    """泛指型指控（无具体人员）+ 官方原文 → 仍然失败关闭。

    这是审计里"9 名公职人员被查"那条：旧实现走
    「NO_ENTITY + official_statement → PASS」分支放行。
    """
    res = pec.check(_ctx("一条红色预警 9名公职人员被查",
                         "中央纪委通报，9名公职人员被查。",
                         extra={"official_statement": FAKE_STATEMENT},
                         url="https://www.ccdi.gov.cn/x"))
    assert res.status == "FAIL"
    assert res.data["evidence_result"] == el.RESULT_NO_ENTITY


def test_assess_topic_generic_accusation_with_statement_still_fails():
    topic = {"title": "一条红色预警 9名公职人员被查",
             "source_url": "https://www.ccdi.gov.cn/x",
             "extra": {"official_statement": FAKE_STATEMENT}}
    findings = pec.assess_topic(topic)
    assert findings
    assert all(f.severity == "blocking" for f in findings)


# ====================================================================
# B. 正规证据链不再被误杀
# ====================================================================
def test_real_evidence_chain_passes(queue):
    """库里有通报 + 人员对得上 → PASS（旧实现会因 _IDENTITY_RE 抽错而误杀）。"""
    seed_official_notice(queue, title=NOTICE_TITLE, entity="张三")
    topic = ev.attach_to_topic(queue, {"title": TITLE, "source_url": "", "extra": {}})

    res = pec.check(_ctx(TITLE, BODY, extra=topic["extra"]))
    assert res.status == "PASS", [(f.code, f.message) for f in res.findings]
    assert res.data["official_verified"] is True

    # 身份抽取必须抽到人名，而不是"属企业原董事长"这种垃圾串
    names = [i["name"] for i in res.data["identities"]]
    assert names == ["张三"], names


def test_identity_extraction_handles_role_before_name():
    """审计实测：旧 ``_IDENTITY_RE`` 在「职务+姓名」上抽出 ``属企业原董事长``。"""
    assert pec.extract_identities("某省属企业原董事长张三被查") == ["张三"]
    assert pec.extract_identities("董事长傅成玉接受审查调查") == ["傅成玉"]
    # 旧实现的错误产物不得再出现
    assert "属企业原董事长" not in pec.extract_identities("某省属企业原董事长张三被查")


def test_real_evidence_but_wrong_person_needs_review(queue):
    """通报里的人与正文里的人不一致 → 需复核，不得 PASS。"""
    from content_quality import official_trust as trust

    seed_official_notice(queue, title="某市副市长李四接受纪律审查和监察调查",
                         entity="李四")
    injected = [trust.seal_record(n) for n in ev.lookup_notices(queue, "李四")]

    res = pec.check(_ctx(TITLE, BODY, extra={"official_evidence": injected}))
    assert res.status != "PASS"
    assert res.data["evidence_result"] == el.RESULT_ENTITY_MISMATCH


# ====================================================================
# C. 字段降级后的剩余用途
# ====================================================================
def test_denial_statement_still_blocks():
    """否定口径提示保留：它只会让结果更严格，不构成绕过。"""
    res = pec.check(_ctx(TITLE, BODY,
                         extra={"official_statement": "经核查，网传张三被查系不实信息。"}))
    assert res.status == "FAIL"
    assert "PUBLIC_EVENT_OFFICIAL_CONTRADICTION" in {f.code for f in res.findings}


def test_statement_presence_is_reported_but_not_trusted():
    """字段存在这件事仍然如实记录（供审计），但它不产生任何"已核实"结论。"""
    res = pec.check(_ctx(TITLE, BODY, extra={"official_statement": FAKE_STATEMENT}))
    assert res.data["official_statement_present"] is True
    assert res.data["official_verified"] is False


# ====================================================================
# D. P0-3：证据库写入口不可绕过
# ====================================================================
@pytest.mark.parametrize("mutate", [
    lambda r: r.update(adapter_key="unknown_adapter"),
    lambda r: r.update(source_url="https://weibo.com/x",
                       official_source_url="https://weibo.com/x"),
    lambda r: r.update(event_id="ev-" + "0" * 20),
    lambda r: r.update(fingerprint="0" * 64),
])
def test_save_official_notice_is_the_only_gate(queue, mutate):
    from ttauto.queue.store import EvidenceWriteRefused

    record = {
        "event_id": el.event_id_for("ccdi_notice", "https://www.ccdi.gov.cn/x"),
        "adapter_key": "ccdi_notice",
        "source_url": "https://www.ccdi.gov.cn/x",
        "official_source_url": "https://www.ccdi.gov.cn/x",
        "title": NOTICE_TITLE,
        "published_at": "2026-10-31T17:30:00+08:00",
        "excerpt": "中央纪委国家监委网站讯 " + NOTICE_TITLE,
        "evidence_excerpt": "中央纪委国家监委网站讯 " + NOTICE_TITLE,
        "involved_entity": "张三",
        "claim_code": "under_investigation",
    }
    record["fingerprint"] = el.notice_fingerprint(record)
    mutate(record)

    with pytest.raises(EvidenceWriteRefused):
        queue.save_official_notice(record)
    assert queue.list_official_notices(limit=10) == []
