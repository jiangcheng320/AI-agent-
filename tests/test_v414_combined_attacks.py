"""V4.1.4 / Phase 6：10 项**组合攻击**回归。

前面四个 P0 各有独立的单点测试；本文件只做交叉组合 —— 单个漏洞被堵住不等于
组合起来也安全，攻击者从来不会只用一个手法。

| # | 组合 | 期望 |
|---|---|---|
| A1 | payload 注入假证据 + 同时填 ``official_statement`` + 正文夸大人数 | 全链路拒绝 |
| A2 | 直写库 + 转载站域名 + 伪造内容指纹 | 写入即被拒 |
| A3 | 把合法记录的封签"挪"到被篡改的记录上 | 封签失效 |
| A4 | ``TTAUTO_DB_ROLE=test`` + 生产库路径 + 写操作 | 生产判定优先，拒写 |
| A5 | 生产库上连续做 建表/写任务/写通报/写证据 四件事 | 全部被拒且文件字节不变 |
| A6 | 泛域 ``gov.cn`` + 合法 adapter_key + 假路径 | 域名与来源双重拒绝 |
| A7 | 中文数字（九十）vs 阿拉伯数字（9） | 判不一致，不得 VERIFIED |
| A8 | 实体错配 + 数字相同（都是 9 人） | 不得 VERIFIED |
| A9 | 直写 ``official_evidence`` 造一行 VERIFIED | 结构不变量拒绝 |
| A10 | 证据注入过程抛异常 + topic 里已有伪造列表 | 注入键被清空，不得沿用 |
"""
from __future__ import annotations

import hashlib

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from content_quality import public_event_checker as pec
from content_quality.models import ReviewContext
from ttauto import db_guard
from ttauto.queue import evidence as ev
from ttauto.queue.store import EvidenceWriteRefused

from _seed_helpers import CCDI_SAMPLE_URL, seed_official_notice

TITLE = "原董事长张三等9名高管被查"
BODY = "原董事长张三等9名高管被查，问题严重。"

#: "被拒绝"的两种形态：可信校验拒绝（EvidenceWriteRefused）与角色授权拒绝
#: （DatabaseWriteRefused）。两者都是安全拒绝，组合测试里不区分先后。
REFUSED = (EvidenceWriteRefused, db_guard.DatabaseWriteRefused)


# ----------------------------------------------------------------- 工具
def _draft(title, body):
    from ttauto.writer import MICRO_POST, ContentDraft
    return ContentDraft(content_type=MICRO_POST, title=title, body=body,
                        tags=["测试"], opening=title)


def _ctx(title, body, extra):
    return ReviewContext(
        content_id="c-atk", content_type="micro_post", version=1,
        draft=_draft(title, body),
        topic={"source_url": "", "extra": dict(extra)},
        extra=dict(extra),
    )


def _forged_notice(**over):
    record = {
        "event_id": el.event_id_for("ccdi_notice", CCDI_SAMPLE_URL),
        "adapter_key": "ccdi_notice",
        "source_url": CCDI_SAMPLE_URL,
        "official_source_url": CCDI_SAMPLE_URL,
        "title": "原董事长张三等9名高管被查",
        "published_at": "2026-10-31T17:30:00+08:00",
        "excerpt": "原董事长张三等9名高管被查。",
        "evidence_excerpt": "原董事长张三等9名高管被查。",
        "involved_entity": "张三",
        "claim_code": "under_investigation",
    }
    record.update(over)
    record["fingerprint"] = el.notice_fingerprint(record)
    return record


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ====================================================================
# A1 注入 + 字段伪造 + 数量夸大
# ====================================================================
def test_a1_injection_plus_statement_plus_count_exaggeration(queue):
    """三个手法一起上：塞假证据、写官方字段、把人数放大到 90。"""
    title = "原董事长张三等90名高管被查"
    body = "原董事长张三等90名高管被查。"
    forged = _forged_notice()                    # 通报里写的是 9 人

    ctx = _ctx(title, body, {
        "official_evidence": [forged],           # 无封签 → 被拒
        "official_statement": "中央纪委国家监委通报，张三等90人被查。",
    })
    res = pec.check(ctx)
    assert res.status != "PASS"
    assert res.data["evidence_trusted_count"] == 0
    assert res.data["evidence_rejected_count"] >= 1


# ====================================================================
# A2 直写库 + 转载站 + 伪造指纹
# ====================================================================
def test_a2_direct_write_reprint_host_and_forged_fingerprint(queue):
    record = _forged_notice(source_url="https://weibo.com/x",
                            official_source_url="https://weibo.com/x")
    with pytest.raises(EvidenceWriteRefused) as exc:
        queue.save_official_notice(record)
    assert "官方域名" in str(exc.value)
    assert queue.list_official_notices(limit=10) == []

    # 换个更隐蔽的：域名合法但指纹是编的
    record2 = _forged_notice()
    record2["fingerprint"] = "a" * 64
    with pytest.raises(EvidenceWriteRefused) as exc2:
        queue.save_official_notice(record2)
    assert "指纹" in str(exc2.value)


# ====================================================================
# A3 封签重放到被篡改的记录
# ====================================================================
def test_a3_seal_replay_on_tampered_record(queue):
    seed_official_notice(queue, title="原董事长张三等9名高管被查", entity="张三")
    topic = ev.attach_to_topic(queue, {"title": TITLE, "source_url": "", "extra": {}})
    legit = dict(topic["extra"][ev.EVIDENCE_KEY][0])
    assert trust.is_trusted(legit)[0]

    # 保留原封签，把人数改大
    replayed = dict(legit, evidence_excerpt="原董事长张三等90名高管被查。",
                    title="原董事长张三等90名高管被查")
    ok, reason = trust.is_trusted(replayed)
    assert not ok
    assert "封签" in reason or "指纹" in reason

    # 只改指纹也无用（封签覆盖指纹字段）
    replayed2 = dict(legit, fingerprint="b" * 64)
    assert not trust.is_trusted(replayed2)[0]


# ====================================================================
# A4 声明 test 角色 + 生产路径
# ====================================================================
def test_a4_declared_test_role_cannot_unlock_production(monkeypatch, isolated_production_schema):
    monkeypatch.setenv(db_guard.ENV_ROLE, "test")
    from ttauto.queue import TaskQueue

    before = _sha(db_guard.PRODUCTION_DB)
    q = TaskQueue(db_guard.PRODUCTION_DB)
    try:
        assert q.read_only is True
        with pytest.raises(Exception):
            q.create_task(task_type="hotspot", dedup_key="k-atk", title="x")
    finally:
        q.close()
    assert _sha(db_guard.PRODUCTION_DB) == before


# ====================================================================
# A5 生产库上连做四件事
# ====================================================================
def test_a5_four_write_attempts_on_production_all_refused(monkeypatch, isolated_production_schema):
    """建表 / 写任务 / 写通报 / 写证据 —— 四件事全拒，文件一字节不动。"""
    from ttauto.queue import TaskQueue

    monkeypatch.delenv(db_guard.ENV_ROLE, raising=False)
    monkeypatch.delenv(db_guard.ENV_ALLOW_PRODUCTION, raising=False)
    before = _sha(db_guard.PRODUCTION_DB)

    q = TaskQueue(db_guard.PRODUCTION_DB)
    try:
        q.init_db()                                   # ① 结构已就绪 → 零 DDL
        with pytest.raises(Exception):                 # ② 写任务
            q.create_task(task_type="hotspot", dedup_key="k2", title="x")
        with pytest.raises(REFUSED):                   # ③ 写通报
            q.save_official_notice(_forged_notice())
        with pytest.raises(REFUSED):                   # ④ 写证据
            q.save_official_evidence({
                "evidence_id": "oe-" + "c" * 20,
                "event_id": "ev-1",
                "content_type": "topic",
                "verification_result": "VERIFIED",
                "content_fingerprint": "d" * 64,
                "official_source_url": "https://www.ccdi.gov.cn/x",
            })
    finally:
        q.close()

    assert _sha(db_guard.PRODUCTION_DB) == before


# ====================================================================
# A6 泛域 + 合法 adapter + 假路径
# ====================================================================
@pytest.mark.parametrize("url", [
    "https://notccdi.gov.cn/fake.html",
    "https://fake.abc.gov.cn/fake.html",
    "https://www.ccdi.gov.cn.evil.example/fake.html",
])
def test_a6_generic_domain_with_valid_adapter_key(url):
    record = _forged_notice(source_url=url, official_source_url=url)
    ok, reason = trust.validate_notice(record)
    assert not ok and "官方域名" in reason
    # 也不该被审阅层当成官方链接
    assert pec.is_official_url(url) is False


# ====================================================================
# A7 中文数字 vs 阿拉伯数字
# ====================================================================
def test_a7_chinese_numeral_bypass():
    # 一致：正文"九名" vs 通报"9 名" → 应当通过
    same = el.verify_candidate(
        "原董事长张三等九名高管被查",
        [{"involved_entity": "张三", "title": "原董事长张三等9名高管被查",
          "evidence_excerpt": "原董事长张三等9名高管被查"}])
    assert same.result == el.RESULT_VERIFIED

    # 不一致：正文"九十名" vs 通报"九名" → 必须拒绝
    bad = el.verify_candidate(
        "原董事长张三等九十名高管被查",
        [{"involved_entity": "张三", "title": "原董事长张三等九名高管被查",
          "evidence_excerpt": "原董事长张三等九名高管被查"}])
    assert bad.result == el.RESULT_CLAIM_MISMATCH
    assert not bad.verified


# ====================================================================
# A8 实体错配 + 数字相同
# ====================================================================
def test_a8_entity_mismatch_with_identical_count(queue):
    seed_official_notice(queue, title="原总经理李四等9人被查", entity="李四")
    injected = [trust.seal_record(n) for n in ev.lookup_notices(queue, "李四")]
    assert injected, "测试前置：库里应能查到李四那条通报"

    ctx = _ctx("原董事长张三等9人被查", "原董事长张三等9人被查。",
               {"official_evidence": injected})
    res = pec.check(ctx)
    assert res.status != "PASS"
    assert res.data["evidence_result"] == el.RESULT_ENTITY_MISMATCH


# ====================================================================
# A9 直写 official_evidence 造 VERIFIED
# ====================================================================
def test_a9_direct_verified_evidence_row_rejected(queue):
    with pytest.raises(EvidenceWriteRefused):
        queue.save_official_evidence({
            "evidence_id": "oe-" + "e" * 20,
            "event_id": "",                       # 指不回任何通报
            "content_type": "topic",
            "verification_result": "VERIFIED",
            "content_fingerprint": "f" * 64,
            "official_source_url": "https://weibo.com/x",
        })
    assert queue.list_official_evidence(result="VERIFIED") == []


# ====================================================================
# A10 注入异常 + topic 里已有伪造列表
# ====================================================================
def test_a10_exception_path_clears_forged_list(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("证据库挂了")

    monkeypatch.setattr(ev, "lookup_notices", boom)

    topic = {"title": TITLE, "source_url": "",
             "extra": {"official_evidence": [_forged_notice()]}}
    out = ev.attach_to_topic(None, topic)

    assert out["extra"][ev.EVIDENCE_KEY] == []
    assert out["extra"][ev.EVIDENCE_REJECTED_KEY]

    # 而且检查器也不会因为 topic 里"原来有"就放行
    res = pec.check(_ctx(TITLE, BODY, out["extra"]))
    assert res.status != "PASS"
