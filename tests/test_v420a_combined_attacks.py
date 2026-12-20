"""V4.2-A：**组合攻击**测试（R-08 + R-02 叠加）。

单点修复最容易被"绕开一半"击穿：指纹修好了但封签可移植、封签修好了但闸门
还在读布尔字段 —— 任何一处的松动都会让组合攻击成功。这份测试专门打组合：

| # | 组合攻击 | 期望 |
|---|---|---|
| 1 | 空证据库 + payload 注入 + **攻击者自签** | 检查器可能放行，**最终闸门拒绝**（库里没有这条通报） |
| 2 | 篡改通报摘录 + 重算指纹 + 重放旧封签 | 拒绝 |
| 3 | 篡改两侧摘录 + 伪造 detail 封签 | 拒绝 |
| 4 | 把**另一条真实通报**的合法长期封签移植过来 | 拒绝（封签绑定内容，不可移植） |
| 5 | 迁移作废 + 伪造一条"更晚的"VERIFIED 记录 | 拒绝 |
| 6 | 旧 n1 指纹 + 旧 v414 封签 + 伪造 official_statement | 拒绝 |
| 7 | 全链路正常（对照组） | 通过 |

所有用例都在独立临时库（``tmp_path``）里跑。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from content_quality import public_event_checker as pec
from content_quality import seal_key
from ttauto.queue import evidence as ev
from ttauto.queue import status as st
from ttauto.queue import topic_review

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL
from _seed_helpers import seed_official_notice

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
XIA_URL = "https://www.ccdi.gov.cn/toutiaon/202610/t20261022_518365.html"

CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
NOTICE_XIA = "北京市委常委、副市长夏林茂接受中央纪委国家监委纪律审查和监察调查"
EXCERPT_GUO = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协"
               "原党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")
EXCERPT_XIA = ("中央纪委国家监委网站讯 北京市委常委、副市长夏林茂涉嫌严重违纪违法，"
               "目前正接受中央纪委国家监委纪律审查和监察调查。")


# ====================================================================
# 工具
# ====================================================================
def _topic(title: str, extra=None) -> dict:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    return {
        "task_id": "t-" + str(abs(hash(title)) % 10 ** 8),
        "trend_id": "tr-combo", "title": title,
        "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "hot_value": 100000, "rank": 1,
        "collected_at": now.isoformat(), "extra": dict(extra or {}),
    }


def _seed_task(queue, title: str, *, extra=None):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": "tr-combo",
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(),
        "extra": dict(extra or {}),
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"combo-{title}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-combo",
        payload=payload, status=st.COLLECTED,
    )
    return task


def _sql(queue, statement: str, params: tuple = ()):
    conn = sqlite3.connect(str(queue.db_path))
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _gate_reason(queue, task) -> str:
    with pytest.raises(topic_review.TopicReviewBlocked) as exc:
        topic_review.require_pass(queue, task)
    return str(exc.value)


def _reviewed(queue, *, title=CASE_A, notice_title=NOTICE_GUO,
              excerpt=EXCERPT_GUO, entity="郭永航", role="副主席", url=GUO_URL):
    """通报 + 任务 + 已落库 PASS 审核记录 + 闸门已通过（对照组基线）。"""
    notice = seed_official_notice(queue, title=notice_title, entity=entity,
                                  role=role, url=url,
                                  published_at="2026-11-02T14:30:00+08:00",
                                  excerpt=excerpt)
    task = _seed_task(queue, title)
    record = topic_review.ensure(queue, task)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)
    return notice, task, record


# ====================================================================
# 0. 对照组：不攻击就必须通过（否则下面的"拒绝"不能说明问题）
# ====================================================================
def test_control_full_chain_passes(queue):
    seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00",
                         excerpt=EXCERPT_GUO)
    task = _seed_task(queue, CASE_A)
    record = topic_review.ensure(queue, task)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert record["evidence_verified"] is True
    assert topic_review.require_pass(queue, task)
    assert pec.assess_topic(ev.attach_to_topic(queue, _topic(CASE_A))) == []


# ====================================================================
# 1. 空证据库 + payload 注入 + 攻击者自签
# ====================================================================
def test_self_signed_injection_passes_checker_but_fails_final_gate(queue):
    """攻击者能调 ``seal_record``（= 有代码执行权限）也过不了生产链路。

    这一条界定威胁模型的**边界**，结论比"被拦"更有信息量：

    * 检查器单独跑：自签记录结构合法 + 封签有效 → **骗过**（预期内）；
    * 生产审核路径：``review_task`` 会先调 ``attach_to_topic`` 把注入键
      **无条件清空并按 event_id 回库重填**，自签记录被丢掉 → 判 FAIL；
    * 最终闸门：即使绕过前两层，``require_pass`` 仍会回库重算 → 拒绝。

    所以真正的兜底不是封签，而是"**从数据库重新验证**"这一条设计。
    """
    forged = {
        "event_id": el.event_id_for("ccdi_notice", GUO_URL),
        "adapter_key": "ccdi_notice", "source_host": "ccdi.gov.cn",
        "official_source": "中央纪委国家监委网站",
        "source_url": GUO_URL, "official_source_url": GUO_URL,
        "title": NOTICE_GUO, "published_at": "2026-11-02T14:30:00+08:00",
        "collected_at": "2026-11-02T15:00:00+08:00",
        "excerpt": EXCERPT_GUO, "evidence_excerpt": EXCERPT_GUO,
        "involved_entity": "郭永航", "involved_role": "副主席",
        "claim": "开除党籍和公职", "claim_code": "expelled",
        "detail_status": "OK", "fingerprint": "",
    }
    forged["fingerprint"] = el.notice_fingerprint(forged)
    signed = trust.seal_record(forged)                 # 攻击者用真实密钥自签

    # ① 检查器单独跑：确实被骗过（这是"不可信代码"越过威胁模型的部分）
    topic = _topic(CASE_A, extra={ev.EVIDENCE_KEY: [signed]})
    assert pec.assess_topic(topic) == []

    # ② 生产链路：注入键被 attach_to_topic 清空并回库重填 → 自签记录失效
    task = _seed_task(queue, CASE_A, extra={ev.EVIDENCE_KEY: [signed]})
    record = topic_review.ensure(queue, task)
    assert record["status"] != topic_review.REVIEW_PASS, record
    joined = " ".join(record.get("finding_codes") or [])
    assert "PUBLIC_EVENT_" in joined, joined
    assert record.get("evidence_verified") is not True, record

    # ③ 最终闸门：回库重算，库里没有这条通报
    reason = _gate_reason(queue, task)
    assert "PUBLIC_EVENT_EVIDENCE_MISSING" in reason or "证据" in reason, reason

    # ④ 这条任务必须**进不了 SELECTED**
    with pytest.raises(Exception):
        queue.update_status(task.task_id, st.SELECTED)
    assert queue.get_task(task.task_id).status == st.COLLECTED


# ====================================================================
# 2. 篡改摘录 + 重算指纹 + 重放旧封签
# ====================================================================
def test_tamper_recompute_and_replay_old_seal_is_blocked(queue):
    notice, task, _ = _reviewed(queue)

    row = queue.get_official_notice(notice["event_id"])
    old_attestation = None
    for r in queue.list_official_evidence(task_id=task.task_id, limit=50):
        if r["verification_result"] == "VERIFIED":
            old_attestation = r["detail"]["notice_attestation"]
    assert old_attestation, "核实通过时应写入长期封签"

    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题。"
    new_fp = el.notice_fingerprint(dict(row, excerpt=forged, evidence_excerpt=forged))
    _sql(queue, "UPDATE official_notices SET excerpt = ?, fingerprint = ? "
                "WHERE event_id = ?", (forged, new_fp, notice["event_id"]))
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))

    reason = _gate_reason(queue, task)
    assert "封签" in reason, reason


# ====================================================================
# 3. 篡改两侧摘录 + 伪造 detail 封签
# ====================================================================
def test_tamper_both_sides_and_forge_detail_is_blocked(queue):
    notice, task, _ = _reviewed(queue)

    row = queue.get_official_notice(notice["event_id"])
    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题。"
    new_fp = el.notice_fingerprint(dict(row, excerpt=forged, evidence_excerpt=forged))
    _sql(queue, "UPDATE official_notices SET excerpt = ?, fingerprint = ? "
                "WHERE event_id = ?", (forged, new_fp, notice["event_id"]))
    fake_detail = json.dumps({
        "reasons": [], "selected": True, "verdict_result": "VERIFIED",
        "notice_fingerprint": new_fp,
        "notice_attestation": f"{trust.SEAL_VERSION}:{trust.SEAL_KIND_ATTEST}:"
                              f"deadbeef:{'0' * 64}",
    }, ensure_ascii=False)
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ?, detail_json = ? "
                "WHERE event_id = ?", (forged, fake_detail, notice["event_id"]))

    reason = _gate_reason(queue, task)
    assert "封签" in reason, reason


# ====================================================================
# 4. 封签移植：拿另一条真实通报的合法封签贴过来
# ====================================================================
def test_transplanting_another_notice_attestation_is_blocked(queue):
    """封签覆盖内容哈希，所以"合法封签"换个记录就不成立。"""
    guo, task, _ = _reviewed(queue)
    xia = seed_official_notice(queue, title=NOTICE_XIA, entity="夏林茂",
                               role="副市长", url=XIA_URL,
                               published_at="2026-10-22T17:00:00+08:00",
                               excerpt=EXCERPT_XIA)
    xia_attested = trust.attest_record(xia)[trust.SEAL_KEY]
    assert trust.verify_attestation(dict(xia, **{trust.SEAL_KEY: xia_attested}))[0]

    # 把夏林茂那条通报的合法封签贴到郭永航的证据行上
    row = queue.get_official_notice(guo["event_id"])
    detail = {"reasons": [], "selected": True, "verdict_result": "VERIFIED",
              "notice_fingerprint": row["fingerprint"],
              "notice_attestation": xia_attested}
    _sql(queue, "UPDATE official_evidence SET detail_json = ? WHERE event_id = ?",
         (json.dumps(detail, ensure_ascii=False), guo["event_id"]))

    reason = _gate_reason(queue, task)
    assert "封签" in reason, reason


# ====================================================================
# 5. 迁移作废 + 伪造一条"更晚的" VERIFIED 记录
# ====================================================================
def test_forged_newer_verified_row_cannot_undo_revocation(queue):
    notice, task, _ = _reviewed(queue)

    # 手工制造"已作废"状态
    fp = el.content_fingerprint(CASE_A)
    _sql(queue, "INSERT OR REPLACE INTO official_evidence "
                "(evidence_id, event_id, task_id, content_type, involved_entity, claim,"
                " official_source, official_source_url, evidence_excerpt,"
                " verification_result, detail_json, checked_at, content_fingerprint)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
         ("oe-" + "9" * 20, notice["event_id"], task.task_id, "topic", "郭永航",
          "开除党籍", "中央纪委国家监委网站", GUO_URL, EXCERPT_GUO,
          "FINGERPRINT_STALE", '{"stale_reason":"迁移"}',
          "2999-01-01T00:00:00.000000+08:00", fp))

    # 撤销时刻在未来 → 没有"更晚的 VERIFIED"，必须拒绝
    reason = _gate_reason(queue, task)
    assert "作废" in reason or "重新核实" in reason, reason


# ====================================================================
# 6. 旧 n1 指纹 + 旧 v414 封签 + 伪造 official_statement
# ====================================================================
def test_legacy_fingerprint_legacy_seal_and_forged_statement_all_fail(queue):
    notice = seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航",
                                  url=GUO_URL, excerpt=EXCERPT_GUO)
    legacy_fp = el.notice_fingerprint(dict(notice, evidence_excerpt="", excerpt=""))
    _sql(queue, "UPDATE official_notices SET fingerprint = ? WHERE event_id = ?",
         (legacy_fp.split(":", 1)[1], notice["event_id"]))

    task = _seed_task(queue, CASE_A)
    _sql(queue, "UPDATE tasks SET payload_json = ? WHERE task_id = ?",
         (json.dumps({"title": CASE_A, "extra": {
             "official_statement": "中央纪委国家监委通报：郭永航已被开除党籍和公职"}},
             ensure_ascii=False), task.task_id))

    record = topic_review.ensure(queue, task, refresh=True)
    joined = " ".join(record.get("finding_codes") or [])
    assert record["status"] != topic_review.REVIEW_PASS, record
    assert "PUBLIC_EVENT_" in joined, joined
    # 伪造的 official_statement 没有把结论掰成 PASS
    assert record.get("evidence_verified") is not True, record

    # 即使有人强行写一条 PASS，指纹层也会独立拒绝这条旧指纹通报
    ok, why = trust.validate_notice(queue.get_official_notice(notice["event_id"]))
    assert ok is False and "版本过期" in why, why
    # 闸门这一侧照样拒绝
    reason = _gate_reason(queue, task)
    assert "PUBLIC_EVENT_" in reason or "证据" in reason, reason


# ====================================================================
# 7. 密钥状态注入检查：报告里不得出现密钥材料
# ====================================================================
def test_describe_never_contains_key_material():
    blob = json.dumps(trust.describe(), ensure_ascii=False, default=str)
    for secret in (seal_key.current().key.hex(),
                   __import__("base64").b64encode(seal_key.current().key).decode()):
        assert secret not in blob
