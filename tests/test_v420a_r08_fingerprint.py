"""V4.2-A 专项测试：R-08 —— 通报指纹必须覆盖正文摘录。

## 锁住什么

R-08 原文：``notice_fingerprint()`` 只覆盖 ``标题|链接|发布时间``，**不含正文
摘录**。后果是「摘录被改写、指纹不变」，而摘录恰恰是"逐项核对"真正依赖的东西。

这份测试按指令三.6 逐条覆盖八种情形：

| # | 情形 | 期望 |
|---|---|---|
| 1 | 只改 ``official_notices.excerpt`` | 拒绝 |
| 2 | 只改 ``official_evidence.evidence_excerpt`` | 拒绝 |
| 3 | 两边摘录同时改 | 拒绝 |
| 4 | 改标题 | 拒绝 |
| 5 | 改链接 | 拒绝 |
| 6 | 改发布时间 | 拒绝 |
| 7 | 正常通报原文不变 | 通过 |
| 8 | 合法更正后的新版本重新核验 | 通过（新版本重新走完核实） |

前六种是**攻击**，必须 FAIL_CLOSED —— 断言到"闸门抛出 TopicReviewBlocked
且原因指向证据"，不是"函数返回 False 就算过"。

## 数据

通报与主张沿用 R03.1 的真实语料（郭永航 / 夏林茂两条 ccdi 通报的标题形态），
不替换成编造人名；全部在独立临时库（``tmp_path``）里跑，不碰生产库。
"""
from __future__ import annotations

import sqlite3

import pytest

from content_quality import evidence_linkage as el
from content_quality import official_trust as trust
from ttauto.queue import evidence as ev
from ttauto.queue import status as st
from ttauto.queue import topic_review

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL
from _seed_helpers import seed_official_notice

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
NOTICE_GUO = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
CASE_A = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"

EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协"
           "原党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")


# ====================================================================
# 工具
# ====================================================================
def _seed_task(queue, title: str):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": "tr-r08",
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(), "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"r08-{title}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-r08",
        payload=payload, status=st.COLLECTED,
    )
    return task


def _reviewed(queue, *, title=CASE_A, notice_title=NOTICE_GUO, excerpt=EXCERPT):
    """建一条"通报 + 任务 + 已落库 PASS 审核记录"的完整链路。"""
    notice = seed_official_notice(queue, title=notice_title, entity="郭永航",
                                  role="副主席", url=GUO_URL,
                                  published_at="2026-11-02T14:30:00+08:00",
                                  excerpt=excerpt)
    task = _seed_task(queue, title)
    record = topic_review.ensure(queue, task)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)
    return notice, task, record


def _sql(queue, statement: str, params: tuple = ()):
    """直接改库（模拟"绕过 ORM 的数据库级篡改"）。

    刻意不用 ``save_official_notice``：那条路会自己重算/校验指纹，
    测不出"有人拿 SQL 直接改"这个现实威胁。
    """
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


def _structure_reason(queue, event_id: str) -> str:
    """``validate_notice`` 对这一行的拒绝原因（用来证明**具体是哪一道**拦下的）。"""
    ok, reason = trust.validate_notice(queue.get_official_notice(event_id))
    assert ok is False, "结构校验竟然通过了 —— 该篡改没有被指纹层拦住"
    return reason


#: 闸门任何一处拒绝都会带这些词之一。断言"具体机制"时用更精确的 ``_structure_reason``，
#: 这里只用于"确实被拦住"的兜底判断。
_EVIDENCE_MARKERS = ("指纹", "封签", "摘录", "改写", "不一致", "NO_EVIDENCE", "不存在")


def _assert_gate_blocked(queue, task, *, expect: str = "") -> str:
    reason = _gate_reason(queue, task)
    assert any(m in reason for m in _EVIDENCE_MARKERS), reason
    if expect:
        assert expect in reason, reason
    return reason


# ====================================================================
# 0. 指纹本身的定义（先把"改什么会变"钉死）
# ====================================================================
def test_fingerprint_is_versioned_and_covers_excerpt():
    base = {"title": "标题", "official_source_url": GUO_URL,
            "published_at": "2026-11-02T14:30:00+08:00", "excerpt": "原文甲"}
    fp = el.notice_fingerprint(base)
    assert fp.startswith(f"{el.FINGERPRINT_VERSION}:")
    assert el.fingerprint_version(fp) == el.FINGERPRINT_VERSION
    assert el.is_current_fingerprint(fp)

    # 四个字段任一变化都必须改变指纹
    for key, value in (("title", "标题改"), ("official_source_url", GUO_URL + "x"),
                       ("published_at", "2026-11-03T00:00:00+08:00"),
                       ("excerpt", "原文乙")):
        changed = dict(base, **{key: value})
        assert el.notice_fingerprint(changed) != fp, f"{key} 变化未反映到指纹"


def test_fingerprint_field_separator_prevents_boundary_collision():
    """``|`` 拼接会碰撞：标题里带 ``|`` 与"字段位移"拼出同一串。"""
    a = {"title": "A|B", "official_source_url": "C", "published_at": "D",
         "excerpt": ""}
    b = {"title": "A", "official_source_url": "B|C", "published_at": "D",
         "excerpt": ""}
    assert el.notice_fingerprint(a) != el.notice_fingerprint(b)


def test_old_fingerprint_never_counts_as_current():
    """旧版（n1）指纹不被当成当前版本；加个 ``n2:`` 前缀也过不了内容校验。"""
    legacy = "a" * 64
    assert el.fingerprint_version(legacy) == "n1"
    assert el.is_current_fingerprint(legacy) is False

    # 版本前缀只做**格式**判别，不是安全边界：伪造前缀骗不过重算
    forged = f"{el.FINGERPRINT_VERSION}:{legacy}"
    assert el.fingerprint_version(forged) == el.FINGERPRINT_VERSION
    record = {"event_id": el.event_id_for("ccdi_notice", GUO_URL),
              "adapter_key": "ccdi_notice", "official_source_url": GUO_URL,
              "title": "标题", "published_at": "2026-11-02T14:30:00+08:00",
              "excerpt": "原文", "fingerprint": forged}
    assert el.notice_fingerprint(record) != forged       # 重算必然不等
    ok, reason = trust.validate_notice(record)
    assert ok is False and "指纹" in reason, reason

    assert el.fingerprint_version("not-a-fingerprint") == ""
    assert el.fingerprint_version("") == ""


# ====================================================================
# 1. 只改 official_notices.excerpt
# ====================================================================
def test_tamper_notice_excerpt_only_is_blocked(queue):
    notice, task, _ = _reviewed(queue)
    _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
         ("中央纪委国家监委网站讯 郭永航同志表现良好，未发现问题。",
          notice["event_id"]))

    assert "指纹" in _structure_reason(queue, notice["event_id"])
    _assert_gate_blocked(queue, task)


# ====================================================================
# 2. 只改 official_evidence.evidence_excerpt
# ====================================================================
def test_tamper_evidence_excerpt_only_is_blocked(queue):
    notice, task, _ = _reviewed(queue)
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ? WHERE event_id = ?",
         ("中央纪委国家监委网站讯 该同志未发现问题。", notice["event_id"]))

    # 通报本身没动 → 结构校验通过、复核也通过，靠"两侧摘录必须一致"拦下
    ok, why = trust.validate_notice(queue.get_official_notice(notice["event_id"]))
    assert ok, why
    _assert_gate_blocked(queue, task, expect="改写")


# ====================================================================
# 3. 两边摘录同时改（R-08 的核心攻击）
# ====================================================================
def test_tamper_both_excerpts_simultaneously_is_blocked(queue):
    """两边一起改 —— V4.1.4 的第 7 项判据在这里是失效的。

    这条用例就是 R-08 的原始场景：改 ``official_notices.excerpt`` 的同时把
    ``official_evidence.evidence_excerpt`` 改成一样，两侧"一致"，旧闸门放行。
    现在有两道拦截：指纹（n2 覆盖摘录）+ 长期封签。
    """
    notice, task, _ = _reviewed(queue)
    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题，报道不实。"
    _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))

    assert "指纹" in _structure_reason(queue, notice["event_id"])
    _assert_gate_blocked(queue, task)


def test_tamper_both_excerpts_and_recompute_fingerprint_is_still_blocked(queue):
    """更狠的一步：连指纹一起重算，让 ``validate_notice`` 也通过。

    这时能拦住的只剩**长期封签**（核实当时那条通报的快照）。
    如果这一步拦不住，R-08 就只是"把门槛抬高了一点"而不是修好。
    """
    notice, task, _ = _reviewed(queue)
    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题，报道不实。"
    row = queue.get_official_notice(notice["event_id"])
    tampered = dict(row, excerpt=forged, evidence_excerpt=forged)
    new_fp = el.notice_fingerprint(tampered)

    _sql(queue, "UPDATE official_notices SET excerpt = ?, fingerprint = ? "
                "WHERE event_id = ?", (forged, new_fp, notice["event_id"]))
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ? WHERE event_id = ?",
         (forged, notice["event_id"]))

    # 结构校验此刻是**通过**的（指纹自洽），说明只靠指纹挡不住这一步
    ok, why = trust.validate_notice(queue.get_official_notice(notice["event_id"]))
    assert ok, why

    _assert_gate_blocked(queue, task, expect="封签")


def test_tamper_both_excerpts_and_forge_detail_attestation_is_blocked(queue):
    """再进一步：把 detail 里的封签也换成一个自造的字符串。"""
    notice, task, _ = _reviewed(queue)
    forged = "中央纪委国家监委网站讯 郭永航同志未发现问题，报道不实。"
    row = queue.get_official_notice(notice["event_id"])
    new_fp = el.notice_fingerprint(dict(row, excerpt=forged))
    _sql(queue, "UPDATE official_notices SET excerpt = ?, fingerprint = ? "
                "WHERE event_id = ?", (forged, new_fp, notice["event_id"]))
    _sql(queue, "UPDATE official_evidence SET evidence_excerpt = ?, detail_json = ? "
                "WHERE event_id = ?",
         (forged,
          '{"reasons": [], "notice_attestation": "v420a:a:deadbeef:' + "0" * 64 + '"}',
          notice["event_id"]))

    _assert_gate_blocked(queue, task)


# ====================================================================
# 4/5/6. 标题 / 链接 / 发布时间
# ====================================================================
@pytest.mark.parametrize("column,value,expect", [
    ("title", "广东省政协原党组成员、副主席郭永航严重违纪违法（标题被改）", "指纹"),
    # 改链接会先撞上"event_id 由链接决定"这条更早的判据 —— 同样是失败关闭
    ("source_url", GUO_URL.replace("520007", "520008"), "event_id"),
    ("published_at", "2026-11-05T00:00:00+08:00", "指纹"),
])
def test_tamper_title_url_or_time_is_blocked(queue, column, value, expect):
    notice, task, _ = _reviewed(queue)
    _sql(queue, f"UPDATE official_notices SET {column} = ? WHERE event_id = ?",
         (value, notice["event_id"]))
    assert expect in _structure_reason(queue, notice["event_id"])
    _assert_gate_blocked(queue, task)


def test_tamper_event_id_is_blocked(queue):
    """改主键 —— ``event_id`` 与 ``adapter_key``/链接不再自洽，失败关闭。"""
    notice, task, _ = _reviewed(queue)
    _sql(queue, "UPDATE official_notices SET event_id = ? WHERE event_id = ?",
         ("ev-" + "0" * 20, notice["event_id"]))
    assert "event_id" in _structure_reason(queue, "ev-" + "0" * 20)
    _assert_gate_blocked(queue, task)


# ====================================================================
# 7. 正常通报原文不变 —— 必须继续通过
# ====================================================================
def test_untampered_notice_still_passes(queue):
    notice, task, _ = _reviewed(queue)
    # 反复过闸门（每次都从库里重新核实），结果必须稳定
    for _ in range(3):
        assert topic_review.require_pass(queue, task)
    rows = queue.list_official_evidence(task_id=task.task_id, limit=50)
    verified = [r for r in rows if r["verification_result"] == "VERIFIED"]
    assert verified, rows
    detail = verified[0]["detail"]
    assert detail["notice_attestation"].startswith(
        f"{trust.SEAL_VERSION}:{trust.SEAL_KIND_ATTEST}:")
    assert detail["notice_fingerprint"] == queue.get_official_notice(
        notice["event_id"])["fingerprint"]


# ====================================================================
# 8. 合法更正后的新版本重新核验 —— 必须能通过
# ====================================================================
def test_legitimate_correction_is_reauthored_then_passes(queue):
    """官方更正通报正文后，**重新核实**应当能通过。

    这条用例防的是"修过头"：如果只要通报变过就永久拒绝，那合规的更正流程
    就被堵死了 —— 那不是安全，是故障。正确行为是"旧结论作废 + 重新核实通过"。
    """
    notice, task, _ = _reviewed(queue)
    corrected = EXCERPT + "（通报正文于 2026-11-03 作出更正，补充了立案依据。）"

    # 走生产写入路径：重算指纹 + 保存（会被 validate_notice 校验）
    row = dict(queue.get_official_notice(notice["event_id"]))
    row["excerpt"] = corrected
    row["evidence_excerpt"] = corrected
    row["fingerprint"] = el.notice_fingerprint(row)
    queue.save_official_notice(row)

    # 更正后旧结论立刻不可用
    first = _gate_reason(queue, task)
    assert "封签" in first or "摘录" in first, first

    # 重新核实 → 凭新正文重新签发封签与指纹快照
    record = topic_review.ensure(queue, task, refresh=True)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)


# ====================================================================
# 指纹代际：旧记录不自动获得新资格
# ====================================================================
def test_legacy_fingerprint_record_is_rejected_by_structure_check(queue):
    """模拟库里还留着 V4.1.4 的 n1 指纹（裸 64 位十六进制，不含摘录）—— 必须拒绝。"""
    notice = seed_official_notice(queue, title=NOTICE_GUO, entity="郭永航",
                                  url=GUO_URL, excerpt=EXCERPT)
    _sql(queue, "UPDATE official_notices SET fingerprint = ? WHERE event_id = ?",
         ("a" * 64, notice["event_id"]))

    ok, reason = trust.validate_notice(queue.get_official_notice(notice["event_id"]))
    assert ok is False
    assert "版本过期" in reason, reason


def test_legacy_fingerprint_is_refused_by_final_gate(queue):
    notice, task, _ = _reviewed(queue)
    _sql(queue, "UPDATE official_notices SET fingerprint = ? WHERE event_id = ?",
         ("b" * 64, notice["event_id"]))
    assert "版本过期" in _structure_reason(queue, notice["event_id"])
    _assert_gate_blocked(queue, task)


# ====================================================================
# 历史记录迁移策略（指令三.4：禁止旧指纹自动获得新验证资格）
# ====================================================================
def _downgrade_to_legacy(queue, event_id: str) -> None:
    """把一条记录改回"V4.1.4 时期的样子"：n1 裸哈希 + 不含摘录的材料。"""
    row = queue.get_official_notice(event_id)
    legacy_fp = el.notice_fingerprint(dict(row, evidence_excerpt="", excerpt=""))
    _sql(queue, "UPDATE official_notices SET fingerprint = ? WHERE event_id = ?",
         (legacy_fp[len(el.FINGERPRINT_VERSION) + 1:], event_id))   # 去掉 n2: 前缀
    assert el.fingerprint_version(queue.get_official_notice(event_id)["fingerprint"]) == "n1"


def test_migration_plan_is_read_only_and_reports_dependents(queue):
    notice, task, _ = _reviewed(queue)
    _downgrade_to_legacy(queue, notice["event_id"])

    before = _sql_count(queue, "official_evidence")
    plan = ev.plan_notice_migration(queue)
    assert plan["notices_stale"] == 1
    assert plan["stale"][0]["event_id"] == notice["event_id"]
    assert plan["stale"][0]["old_version"] == "n1"
    assert [x["task_id"] for x in plan["evidence_to_invalidate"]] == [task.task_id]
    assert plan["writes_performed"] == 0
    assert _sql_count(queue, "official_evidence") == before, "计划阶段不得写库"


def test_migration_does_not_silently_bless_old_conclusions(queue):
    """迁移只重算指纹，并把旧结论标为作废 —— 不"洗白"历史结论。"""
    notice, task, _ = _reviewed(queue)
    _downgrade_to_legacy(queue, notice["event_id"])

    result = ev.apply_notice_migration(queue)
    assert result["notices_rewritten"] == 1
    assert result["evidence_marked_stale"] >= 1

    upgraded = queue.get_official_notice(notice["event_id"])
    assert el.is_current_fingerprint(upgraded["fingerprint"])

    rows = queue.list_official_evidence(task_id=task.task_id, limit=50)
    stale = [r for r in rows if r["verification_result"] == "FINGERPRINT_STALE"]
    assert stale, rows
    assert "迁移" in stale[0]["detail"].get("stale_reason", "")

    # 迁移后闸门必须拒绝，直到按新指纹重新核实
    reason = _gate_reason(queue, task)
    assert "FINGERPRINT_STALE" in reason or "重新核实" in reason, reason

    # 重新核实 → 通过
    record = topic_review.ensure(queue, task, refresh=True)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert topic_review.require_pass(queue, task)


def test_migration_refuses_read_only_database(queue):
    """生产库默认只读 —— 迁移必须显式声明可写，不能"顺手改一下真库"。"""
    from ttauto.queue import TaskQueue

    ro = TaskQueue(queue.db_path, read_only=True)
    try:
        assert ro.read_only is True
        with pytest.raises(RuntimeError):
            ev.apply_notice_migration(ro)
    finally:
        ro.close()


def _sql_count(queue, table: str) -> int:
    conn = sqlite3.connect(str(queue.db_path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()
