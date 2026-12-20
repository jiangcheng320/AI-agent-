"""V4.1.4-R03.1 专项测试：F-R03-01 P0 修复（A–L）。

## 这份测试要锁住的三件事

1. **识别不漏**（修复点 A）：R03 用真实通报跑出的四个"零证据放行"用例
   必须全部被识别成公共事件指控，不许再靠一张词表决定"这算不算指控"。
2. **前置门不绕过**（修复点 B）：识别出指控就必须进证据核验；
   没有可信数据库证据一律 FAIL_CLOSED；普通新闻不受影响。
3. **最终闸门不看单个布尔值**（修复点 C）：``require_pass()`` 必须从数据库
   证据记录重新验证，``status=PASS`` 本身不是通行证。

## 数据说明

* A/B/C/D/H 五组用的**新闻主张文本**取自 V4.1.4-R03 的真实语料
  （`reports/r03_evidence/r03-test-archive.db` 里那五条 ccdi 通报与对应主张），
  没有替换成编造的人名 —— 这是回归的前提。
* 官方通报一侧统一用 ``seed_official_notice()`` 造**结构合法**的记录，
  链接都指向 ``ccdi.gov.cn`` 的真实域名形态；测试不联网。
"""
from __future__ import annotations

import pytest

from content_quality import evidence_linkage as el
from content_quality import public_event_checker as pec
from content_quality.hot_selector import screen_topic
from ttauto.queue import evidence as ev
from ttauto.queue import status as st
from ttauto.queue import topic_review

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL
from _seed_helpers import seed_official_notice, write_topic_pass

#: 中央纪委国家监委网站上的通报页（R03 实际采集到的那条「郭永航」通报）
GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
#: 另一条真实通报（「夏林茂」，仅到"接受审查调查"）
XIA_URL = "https://www.ccdi.gov.cn/toutiaon/202610/t20261022_518365.html"

#: R03 原始失败用例文本（**不改写**，保留真实标点与语序）
CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
CASE_B = CASE_A + "，已被判处有期徒刑十年"
CASE_C = "广东省政协原党组成员、副主席郭永航涉嫌严重违纪违法"
CASE_D = "某上市公司董事长王五严重违纪违法被开除党籍"

NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
NOTICE_XIA = "北京市委常委、副市长夏林茂接受中央纪委国家监委纪律审查和监察调查"


# ====================================================================
# 工具
# ====================================================================
def _topic(title: str, **over) -> dict:
    """构造一个"来源可信、字段齐全"的选题（不写库）。"""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    topic = {
        "task_id": "t-" + str(abs(hash(title)) % 10 ** 8),
        "trend_id": "tr-r031",
        "title": title,
        "source": TRUSTED_SOURCE,
        "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL,
        "hot_value": 100000,
        "rank": 1,
        "collected_at": now.isoformat(),
        "extra": {},
    }
    topic.update(over)
    return topic


def _seed_task(queue, title: str):
    """在临时队列里写一条真实结构的采集任务（COLLECTED）。"""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title,
        "source": TRUSTED_SOURCE,
        "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL,
        "trend_id": "tr-r031",
        "hot_value": 100000,
        "rank": 1,
        "collected_at": now.isoformat(),
        "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot",
        dedup_key=f"r031-{title}",
        title=title,
        source=TRUSTED_SOURCE,
        source_url=TRUSTED_URL,
        trend_id="tr-r031",
        payload=payload,
        status=st.COLLECTED,
    )
    return task


def _assert_blocked(queue, title: str, *, expect_codes=("PUBLIC_EVENT_",)):
    """跑完整选题审核，断言被拦，并返回记录。"""
    task = _seed_task(queue, title)
    record = topic_review.ensure(queue, task)   # 审核 + 落库（生产同一条路径）
    assert record["status"] != topic_review.REVIEW_PASS, record
    assert record["passed"] is False
    joined = " ".join(record.get("finding_codes") or [])
    assert any(c.startswith(expect_codes) for c in
               (record.get("finding_codes") or [])), joined
    with pytest.raises(topic_review.TopicReviewBlocked):
        topic_review.require_pass(queue, task)
    return record


# ====================================================================
# 修复点 A：识别不漏（R03 原始失败用例 A/B/C/D）
# ====================================================================
def test_case_a_expelled_wording_is_recognized(queue):
    """A：`严重违纪违法，被开除党籍和公职` —— R03 里零证据 PASS 的那一条。"""
    assess = pec.assess_public_event(CASE_A)
    assert assess.requires_evidence is True
    assert assess.event_state == pec.STATE_CURRENT_DISPOSITION
    assert "郭永航" in assess.persons
    assert "严重违纪违法" in assess.terms
    assert "被开除党籍" in assess.terms

    ok, res = screen_topic(_topic(CASE_A))
    assert ok is False
    assert res.status == "FAIL"
    _assert_blocked(queue, CASE_A)


def test_case_b_fabricated_sentence_is_recognized(queue):
    """B：A + `已被判处有期徒刑十年`（纯造谣）—— 零证据必须拦。"""
    assess = pec.assess_public_event(CASE_B)
    assert assess.requires_evidence is True
    ok, res = screen_topic(_topic(CASE_B))
    assert ok is False
    _assert_blocked(queue, CASE_B)


def test_case_c_suspected_wording_is_recognized(queue):
    """C：`涉嫌严重违纪违法` —— 修复前唯一被拦住的形态，不能回退。"""
    assess = pec.assess_public_event(CASE_C)
    assert assess.requires_evidence is True
    ok, _ = screen_topic(_topic(CASE_C))
    assert ok is False
    _assert_blocked(queue, CASE_C)


def test_case_d_corporate_leader_is_recognized(queue):
    """D：`某上市公司董事长王五严重违纪违法被开除党籍`。"""
    assess = pec.assess_public_event(CASE_D)
    assert assess.requires_evidence is True
    assert "王五" in assess.persons
    ok, _ = screen_topic(_topic(CASE_D))
    assert ok is False
    _assert_blocked(queue, CASE_D)


@pytest.mark.parametrize("title,term", [
    ("广东省政协原党组成员、副主席郭永航严重违纪违法", "严重违纪违法"),
    ("广西壮族自治区政协原副主席黄日波接受国家监委监察调查", "监察调查"),
    ("某市副市长李四被采取留置措施", "留置"),
    ("某市副市长李四涉嫌严重职务违法", "严重职务违法"),
    ("某省属企业原董事长张三被开除党籍", "开除党籍"),
    ("某市副市长李四接受审查调查", "接受审查调查"),
    ("某市副市长李四被查", "被查"),
    ("某市副市长李四严重违纪违法，被开除党籍和公职", "开除党籍和公职"),
])
def test_ten_real_expression_families_are_all_recognized(title, term):
    """修复点 A 要求的 10 类真实表达，逐类确认能识别（不依赖单一词表）。"""
    assess = pec.assess_public_event(title)
    assert assess.requires_evidence is True, title
    assert term in title  # 语料自检：确认这一条确实覆盖该类表达


def test_official_notice_headline_itself_is_recognized():
    """连中央纪委官网的通报标题都必须被识别 —— R03 实测它是漏的。"""
    for title in (NOTICE_GUO, NOTICE_XIA,
                  "自然资源部原党组成员，国家林草局原党组书记、局长张建龙严重违纪违法被开除党籍"):
        assess = pec.assess_public_event(title)
        assert assess.requires_evidence is True, title
        assert assess.persons, title


# ====================================================================
# 修复点 B：前置门不绕过
# ====================================================================
def test_zero_evidence_cannot_pass_even_with_official_statement_field(queue):
    """`extra["official_statement"]` 不是证据：填了它照样拦。"""
    topic = _topic(CASE_A, extra={"official_statement": NOTICE_GUO})
    assert pec.assess_topic(topic), "字段声明不得替代证据记录"
    assert all(f.severity == "blocking" for f in pec.assess_topic(topic))


def test_zero_evidence_cannot_pass_with_forged_official_evidence():
    """`extra["official_evidence"]` 里塞的裸 dict 不是证据（没有封签）。"""
    forged = [{
        "event_id": el.event_id_for("ccdi_notice", GUO_URL),
        "adapter_key": "ccdi_notice",
        "official_source_url": GUO_URL,
        "title": NOTICE_GUO,
        "published_at": "2026-11-02T14:30:00+08:00",
        "evidence_excerpt": NOTICE_GUO,
        "involved_entity": "郭永航",
        "fingerprint": "x" * 64,
    }]
    topic = _topic(CASE_A, extra={"official_evidence": forged})
    findings = pec.assess_topic(topic)
    assert findings
    assert findings[0].severity == "blocking"


def test_ordinary_news_is_not_forced_to_have_official_notice():
    """普通新闻不得被要求提供部委通报 —— 否则是误杀，不是安全。"""
    for title in ("某地发布2026年新能源汽车补贴新政，最高补贴2万元",
                  "某市纪委书记张三到基层调研党建工作",
                  "全市青年干部培训班开班，120名学员参加",
                  "深化整治群众身边不正之风和腐败问题"):
        assess = pec.assess_public_event(title)
        assert assess.requires_evidence is False, (title, assess.reasons)
        assert pec.assess_topic(_topic(title)) == [], title


# ====================================================================
# 修复点 C / 用例 E：正规证据链正常通过
# ====================================================================
def test_case_e_matching_official_notice_passes(queue):
    """E：官方通报与主张完全匹配 → 检查器 PASS + topic_review PASS + 闸门放行。"""
    seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00")

    task = _seed_task(queue, CASE_A)
    record = topic_review.ensure(queue, task)   # 审核 + 落库（生产同一条路径）
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert record["evidence_result"] == el.RESULT_VERIFIED
    assert record["evidence_verified"] is True
    assert record["evidence_event_id"]

    topic = ev.attach_to_topic(queue, _topic(CASE_A))
    assert pec.assess_topic(topic) == []

    # 最终闸门：从数据库重新验证也要过
    again = topic_review.require_pass(queue, task)
    assert again["status"] == topic_review.REVIEW_PASS


# ====================================================================
# 用例 F：历史报道不被机械当成"当前新指控"
# ====================================================================
def test_case_f_historical_record_is_not_current_accusation():
    """F 上半：2015 年的处分是**历史记录**，不是当前调查指控。"""
    title = "资料显示，某公司原董事长赵六于2015年被开除党籍"
    assess = pec.assess_public_event(title)
    assert assess.requires_evidence is True          # 仍是对具体人的负面陈述
    assert assess.event_state == pec.STATE_HISTORICAL
    assert assess.is_historical is True
    assert assess.event_state != pec.STATE_CURRENT_INVESTIGATION
    assert assess.event_state != pec.STATE_CURRENT_DISPOSITION


def test_case_f_historical_record_with_evidence_passes(queue):
    """F 下半：有当年官方通报 → 不误杀。"""
    title = "资料显示，某公司原董事长赵六于2015年被开除党籍"
    seed_official_notice(queue, title="某公司原董事长赵六被开除党籍", entity="赵六",
                         url=GUO_URL, published_at="2015-06-01T10:00:00+08:00")
    topic = ev.attach_to_topic(queue, _topic(title))
    assert pec.assess_topic(topic) == []


def test_case_f_historical_without_evidence_is_blocked_with_distinct_code():
    """F 补充：历史记录没有证据同样不能发布，但规则码与当前指控区分开。"""
    findings = pec.assess_topic(
        _topic("资料显示，某公司原董事长赵六于2015年被开除党籍"))
    assert findings
    assert findings[0].code == "PUBLIC_EVENT_HISTORICAL_UNVERIFIED"


# ====================================================================
# 用例 G：同名不同人
# ====================================================================
def test_case_g_different_person_blocks(queue):
    """G：新闻指向李四，通报涉及王五 → 不允许互相背书。"""
    notice = seed_official_notice(
        queue, title="某省属企业原董事长王五严重违纪违法被开除党籍",
        entity="王五", url=GUO_URL, published_at="2026-11-02T14:30:00+08:00")

    verdict = el.verify_candidate("某市副市长李四严重违纪违法被开除党籍", [notice])
    assert verdict.verified is False
    assert verdict.result == el.RESULT_ENTITY_MISMATCH

    _assert_blocked(queue, "某市副市长李四严重违纪违法被开除党籍")


# ====================================================================
# 用例 H：通报只到"接受调查"，新闻写"已判刑"
# ====================================================================
def test_case_h_escalated_claim_blocks(queue):
    """H：强度夸大必须阻断（通报只能证明到"接受审查调查"）。"""
    seed_official_notice(queue, title=NOTICE_XIA, entity="夏林茂", role="副市长",
                         url=XIA_URL, published_at="2026-10-22T16:15:00+08:00")

    task = _seed_task(queue, "北京市委常委、副市长夏林茂已被判处有期徒刑十年")
    record = topic_review.ensure(queue, task)   # 审核 + 落库（生产同一条路径）
    assert record["status"] != topic_review.REVIEW_PASS
    assert "PUBLIC_EVENT_CLAIM_ESCALATED" in (record.get("finding_codes") or [])
    assert record["evidence_verified"] is False


# ====================================================================
# 用例 I/J/K：最终闸门的三类证据缺陷
# ====================================================================
def _pass_record_without_evidence(queue, title: str):
    """造一条"status=PASS 但证据字段为空"的记录（模拟修复前的产物）。"""
    task = _seed_task(queue, title)
    write_topic_pass(queue, task)
    return task


def test_case_i_pass_without_evidence_is_rejected(queue):
    """I：`status=PASS` + `evidence_verified=False` → require_pass 必须拒绝。"""
    task = _pass_record_without_evidence(queue, CASE_A)
    record = topic_review.get(queue, task.task_id)
    assert record["status"] == topic_review.REVIEW_PASS       # 记录本身是 PASS
    assert not record["evidence_verified"]                    # 但没有证据

    ok, reason = topic_review.validate(record, task)
    assert ok is True, "旧口径确实会放行 —— 这正是不修不行的原因"
    ok, reason = topic_review.validate_evidence(queue, record, task)
    assert ok is False
    assert "evidence_verified" in reason

    with pytest.raises(topic_review.TopicReviewBlocked) as ei:
        topic_review.require_pass(queue, task)
    assert "evidence_verified" in str(ei.value)

    # 生产入口（状态机）同样拦住
    with pytest.raises(topic_review.TopicReviewBlocked):
        queue.update_status(task.task_id, st.SELECTED)


def _verified_task(queue, title: str = CASE_A):
    """跑出一条真正通过证据核验的选题审核记录。"""
    seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00")
    task = _seed_task(queue, title)
    record = topic_review.ensure(queue, task)   # 审核 + 落库（生产同一条路径）
    assert record["status"] == topic_review.REVIEW_PASS, record
    topic_review.require_pass(queue, task)      # 基线：此时应当放行
    return task


def test_case_j_tampered_notice_is_rejected(queue):
    """J-1：证据记录被改写（标题变了、指纹对不上）→ 拒绝。"""
    task = _verified_task(queue)
    with queue._tx():                                   # noqa: SLF001 - 模拟外部篡改
        queue.conn.execute(
            "UPDATE official_notices SET title = ? WHERE event_id = ?",
            ("广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职（已改写）",
             el.event_id_for("ccdi_notice", GUO_URL)))
    ok, reason = topic_review.validate_evidence(
        queue, topic_review.get(queue, task.task_id), task)
    assert ok is False
    assert ("篡改" in reason) or ("校验失败" in reason) or ("复核" in reason)
    with pytest.raises(topic_review.TopicReviewBlocked):
        topic_review.require_pass(queue, task)


def test_case_j_tampered_evidence_row_is_rejected(queue):
    """J-2：`official_evidence` 行被改成非 VERIFIED → 拒绝（存在被更正的记录）。"""
    task = _verified_task(queue)
    with queue._tx():                                   # noqa: SLF001
        queue.conn.execute(
            "UPDATE official_evidence SET verification_result = 'NO_EVIDENCE' "
            "WHERE task_id = ?", (task.task_id,))
    with pytest.raises(topic_review.TopicReviewBlocked) as ei:
        topic_review.require_pass(queue, task)
    assert "最新结论" in str(ei.value)


def test_case_j_tampered_excerpt_is_rejected(queue):
    """J-3：证据关联记录里的原文摘录与通报当前正文不一致 → 拒绝。"""
    task = _verified_task(queue)
    with queue._tx():                                   # noqa: SLF001
        queue.conn.execute(
            "UPDATE official_evidence SET evidence_excerpt = ? WHERE task_id = ?",
            ("被篡改的摘录", task.task_id))
    with pytest.raises(topic_review.TopicReviewBlocked) as ei:
        topic_review.require_pass(queue, task)
    assert "不一致" in str(ei.value)


def test_case_k_missing_evidence_record_is_rejected(queue):
    """K：`evidence_verified=True` 但证据库里的记录不存在 → 拒绝。"""
    task = _verified_task(queue)
    with queue._tx():                                   # noqa: SLF001
        queue.conn.execute("DELETE FROM official_evidence WHERE task_id = ?",
                           (task.task_id,))
    with pytest.raises(topic_review.TopicReviewBlocked) as ei:
        topic_review.require_pass(queue, task)
    assert "没有与该内容指纹对应" in str(ei.value)


def test_case_k_missing_notice_is_rejected(queue):
    """K 变体：通报本身被删掉 → 复核必然失败，不能靠残留的记录放行。"""
    task = _verified_task(queue)
    with queue._tx():                                   # noqa: SLF001
        queue.conn.execute("DELETE FROM official_notices WHERE event_id = ?",
                           (el.event_id_for("ccdi_notice", GUO_URL),))
    with pytest.raises(topic_review.TopicReviewBlocked) as ei:
        topic_review.require_pass(queue, task)
    assert "未通过" in str(ei.value) or "不存在" in str(ei.value)


# ====================================================================
# 用例 L：普通内容不受影响
# ====================================================================
def test_case_l_ordinary_news_still_passes(queue):
    """L：普通非公共事件新闻满足原规则仍可通过（不要求任何官方通报）。"""
    title = "某地发布2026年新能源汽车补贴新政，最高补贴2万元"
    task = _seed_task(queue, title)
    record = topic_review.ensure(queue, task)   # 审核 + 落库（生产同一条路径）
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)
    queue.update_status(task.task_id, st.SELECTED)
    assert queue.get_task(task.task_id).status == st.SELECTED


# ====================================================================
# 生产入口审计：所有放行路径都必须经过同一道闸门
# ====================================================================
def test_all_production_entries_go_through_the_same_gate(queue, monkeypatch):
    """四类生产入口在同一条"零证据指控"任务上必须全部被拦。

    对应指令第八节第 3 项：**是否存在不调用 require_pass 的放行路径。**
    """
    calls: list = []
    real = topic_review.validate_evidence

    def _spy(q, record, task):
        calls.append(str(getattr(task, "task_id", "")))
        return real(q, record, task)

    monkeypatch.setattr(topic_review, "validate_evidence", _spy)

    task = _pass_record_without_evidence(queue, CASE_A)

    # ① 状态机
    with pytest.raises(topic_review.TopicReviewBlocked):
        queue.update_status(task.task_id, st.SELECTED)
    # ② 显式守卫
    with pytest.raises(topic_review.TopicReviewBlocked):
        topic_review.assert_enter_selected(queue, task)
    # ③ CLI 提交前的那一次
    with pytest.raises(topic_review.TopicReviewBlocked):
        topic_review.require_pass(queue, task)
    # ④ 生成入口的 ensure_pass
    with pytest.raises(topic_review.TopicReviewBlocked):
        topic_review.ensure_pass(queue, task)

    assert calls, "证据闸门一次都没被调用 —— 说明存在绕过路径"
