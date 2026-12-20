"""V4.2-A.3 / R-14：发布前最终证据复核。

## R-14 是什么

V4.2-A.2 的只读验收确认：``content_quality/release_gate.py`` 全文**没有**
``topic_review`` / ``require_pass`` / ``validate_evidence`` / ``verify_attestation``
任何一个符号。证据闸门的唯一触发点是 ``TaskQueue.update_status`` 里
``COLLECTED → SELECTED`` 那一处跳转。

于是存在一个时序缺口：

```
进 SELECTED 时证据链是好的  ──→  之后通报被更正 / 撤销 / 改写
                              ──→  tasks.status 仍是 READY
                              ──→  发布闸门只看 READY，照旧放行
```

``READY`` / ``PASS`` / ``evidence_verified`` 都是**历史账**：它们记录"当时合格"，
不记录"现在是否合格"。R-14 要求发布前把整条链**重新推导**一遍。

## 修复

:meth:`ReleaseGate._final_evidence_review` 在 ``check_by_task_id()`` 内部运行，
产出的检查项通过 ``_extra_checks`` 并入 ``check()`` 的 ``all(c.ok ...)`` ——
与内置 13 项同等权重，没有"只记录不影响结论"的软检查。

七项判据：

| # | 判据 | 检查项名 | 由谁重新推导 |
|---|---|---|---|
| 1 | 内容指纹绑定当前内容 | ``review_record_exists``（按当前 sha 查） | 闸门自己重算哈希 |
| 2 | 最新 topic_review 有效 | ``topic_review_valid`` | ``topic_review.validate()`` |
| 3 | 官方通报仍然有效 | ``evidence_chain_valid`` | ``validate_evidence()`` 重跑 ``evidence.verify`` |
| 4 | 证据未撤销/更正 | ``evidence_chain_valid`` | ``FINGERPRINT_STALE`` + 最新结论 |
| 5 | 长期封签 | ``evidence_chain_valid`` | ``verify_attestation``（HMAC） |
| 6 | 签名密钥可用 | ``seal_key_available`` | ``seal_key.status()`` |
| 7 | 素材授权 | ``license_ok`` + 文件哈希复算 | 素材库重读 |

## 本文件怎么测

**不调用任何真实发布服务。** ``ToutiaoPublisher.publish()`` 本身在没有真实通道时
必然抛 ``PublishBlockedError``，所以"经过发布器"这一步是安全的、也是必要的 ——
它证明闸门确实长在发布链路上。

断言一律落在**具体检查项名**上（``_failed()``），而不是笼统的 ``ok is False``：
否则"因为内容烂而拒绝"会被误读成"因为证据失效而拒绝"，证明不了任何事。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import ReleaseGate  # noqa: E402
from content_quality import evidence_linkage as el  # noqa: E402
from content_quality import official_trust as trust  # noqa: E402
from content_quality import public_event_checker as pec  # noqa: E402
from content_quality import seal_key  # noqa: E402
from ttauto.queue import status as st  # noqa: E402
from ttauto.queue import topic_review  # noqa: E402

from _seed_helpers import TRUSTED_ADAPTER, TRUSTED_SOURCE, TRUSTED_URL  # noqa: E402
from _seed_helpers import seed_official_notice  # noqa: E402

GUO_URL = "https://www.ccdi.gov.cn/toutiaon/202611/t20261102_520007.html"
CASE_TITLE = "广东省政协原党组成员、副主席郭永航严重违纪违法，被开除党籍和公职"
NOTICE_TITLE = "广东省政协原党组成员、副主席郭永航严重违纪违法被开除党籍和公职"
EXCERPT = ("中央纪委国家监委网站讯 经中共中央批准，中央纪委国家监委对广东省政协原"
           "党组成员、副主席郭永航严重违纪违法问题进行了立案审查调查。")

#: 六个证据相关检查项名（内置 13 项之外的部分）
EVIDENCE_CHECKS = {
    "topic_review_present",
    "topic_review_valid",
    "evidence_chain_valid",
    "seal_key_available",
    "topic_review_readable",
    "evidence_scope_resolved",
}


# ====================================================================
# 工具
# ====================================================================
class _NoRecorder:
    """空审核仓库：让内置 13 项里的 "review_record_exists" 一定不通过。

    这样每个用例的失败项里都会稳定出现 ``review_record_exists``，
    我们就可以**排除它**、只看证据层的检查项翻转 —— 断言因此不会互相污染。
    """

    def latest_matching(self, content_id, sha):        # noqa: ARG002
        return None


class _Mut(SimpleNamespace):
    """真实任务的"被改动"包装（只改属性，不动数据库）。"""


def _gate(queue, recorder=None) -> ReleaseGate:
    return ReleaseGate(recorder or _NoRecorder(), timezone="Asia/Shanghai",
                       task_queue=queue)


def _failed(res) -> set:
    return {c.name for c in res.checks if not c.ok}


def _checks(res) -> dict:
    return {c.name: c for c in res.checks}


def _evidence_failed(res) -> set:
    """只看证据层的失败项（排除内置 13 项，避免"因为别的原因拒绝"）。"""
    return _failed(res) & EVIDENCE_CHECKS


def _sql(queue, statement: str, params: tuple = ()):
    conn = sqlite3.connect(str(queue.db_path))
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _rows(queue, statement: str, params: tuple = ()) -> list:
    conn = sqlite3.connect(str(queue.db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(statement, params).fetchall()]
    finally:
        conn.close()


def _seed_chain(queue, *, title: str = CASE_TITLE):
    """通报 + 任务 + 真实选题 PASS 记录 + 真实证据链（对照组基线）。"""
    seed_official_notice(queue, title=NOTICE_TITLE, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00",
                         excerpt=EXCERPT)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=8)))
    payload = {
        "content": {"content_type": "micro_post", "body": title},
        "title": title, "source": TRUSTED_SOURCE, "adapter_key": TRUSTED_ADAPTER,
        "source_url": TRUSTED_URL, "trend_id": "tr-r14",
        "hot_value": 100000, "rank": 1, "collected_at": now.isoformat(),
        "extra": {},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"r14-{title}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-r14",
        payload=payload, content_type="micro_post", status=st.READY,
    )
    record = topic_review.ensure(queue, task)
    assert record["status"] == topic_review.REVIEW_PASS, record
    assert record["evidence_verified"] is True, record
    task = queue.get_task(task.task_id)
    return task, record


def _evidence_rows(queue, task_id: str) -> list:
    return _rows(queue, "SELECT * FROM official_evidence WHERE task_id = ?",
                 (task_id,))


# ====================================================================
# 场景 1：正向对照 —— 完整链必须让证据层全绿
# ====================================================================
def test_r14_01_control_full_chain_passes_evidence_layer(queue):
    """不攻击就必须通过：否则后面所有"拒绝"都说明不了问题。"""
    task, _ = _seed_chain(queue)
    assert pec.assess_public_event(task.title).requires_evidence is True, \
        "用例前提不成立：这条标题不属于公共事件指控"

    res = _gate(queue).check_by_task_id(task.task_id)

    checks = _checks(res)
    # 有记录时不会产生 ``topic_review_present``（它只在**缺失**时登记失败项），
    # 所以对照组的断言落在"有效"这一项上。
    assert "topic_review_present" not in _failed(res), _failed(res)
    for name in ("topic_review_valid", "evidence_chain_valid", "seal_key_available"):
        assert name in checks, f"证据层缺少检查项 {name}：{sorted(checks)}"
        assert checks[name].ok is True, f"{name} 未通过：{checks[name].detail}"

    assert checks["topic_review_valid"].detail == "选题审核记录有效且绑定当前任务内容"

    # 证据层全绿；此时整体 ok 可能仍为 False（缺质量审核记录，属另一层），
    # 但那不属于 R-14 的判定范围 —— 上面已逐个断言。
    assert res.trusted is True


# ====================================================================
# 场景 2：完全没有选题审核记录
# ====================================================================
def test_r14_02_missing_topic_review_is_rejected(queue):
    """公共事件指控没有选题记录 → 拒绝（不得拿 READY 顶替）。"""
    seed_official_notice(queue, title=NOTICE_TITLE, entity="郭永航", role="副主席",
                         url=GUO_URL, published_at="2026-11-02T14:30:00+08:00",
                         excerpt=EXCERPT)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=8)))
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key="r14-none", title=CASE_TITLE,
        content_type="micro_post",
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-r14",
        payload={"title": CASE_TITLE, "source": TRUSTED_SOURCE,
                 "content": {"content_type": "micro_post", "body": CASE_TITLE},
                 "adapter_key": TRUSTED_ADAPTER, "source_url": TRUSTED_URL,
                 "trend_id": "tr-r14", "hot_value": 1, "rank": 1,
                 "collected_at": now.isoformat(), "extra": {}},
        status=st.READY,
    )
    assert queue.get_topic_review(task.task_id) is None, "前置条件不成立"

    res = _gate(queue).check_by_task_id(task.task_id)

    failed = _evidence_failed(res)
    assert "topic_review_present" in failed, _checks(res)
    assert "选题审核记录" in _checks(res)["topic_review_present"].detail


# ====================================================================
# 场景 3：选题审核结论是 FAIL
# ====================================================================
def test_r14_03_topic_review_fail_is_rejected(queue):
    """记录存在但结论 FAIL → 拒绝（存在 ≠ 合格）。"""
    task, _ = _seed_chain(queue)
    _sql(queue, "UPDATE topic_reviews SET status = 'FAIL' WHERE task_id = ?",
         (task.task_id,))

    res = _gate(queue).check_by_task_id(task.task_id)

    assert "topic_review_valid" in _evidence_failed(res), _checks(res)
    assert "FAIL" in _checks(res)["topic_review_valid"].detail


# ====================================================================
# 场景 4：规则库版本变化
# ====================================================================
def test_r14_04_ruleset_version_drift_is_rejected(queue):
    """规则库升级后旧 PASS 不再算数 —— 必须重新审核。"""
    task, _ = _seed_chain(queue)
    _sql(queue, "UPDATE topic_reviews SET ruleset_version = 'v-dinosour' "
                "WHERE task_id = ?", (task.task_id,))

    res = _gate(queue).check_by_task_id(task.task_id)

    assert "topic_review_valid" in _evidence_failed(res), _checks(res)
    assert "规则库版本" in _checks(res)["topic_review_valid"].detail


# ====================================================================
# 场景 5：任务内容变了（指纹不匹配）
# ====================================================================
def test_r14_05_changed_source_url_breaks_topic_fingerprint(queue):
    """任务内容变了，旧选题记录作废 —— 即使标题没动。"""
    task, _ = _seed_chain(queue)
    tampered = _Mut(**{**task.__dict__,
                       "source_url": "https://evil.example.com/hot"})

    res = _gate(queue).check_by_task_id(task.task_id, )
    # 用真实库里那条任务先确认对照通过
    assert _checks(res)["topic_review_valid"].ok is True

    # 再直接对"被改过的任务对象"跑证据层
    checks = _gate(queue)._final_evidence_review(tampered, tid=task.task_id)
    by_name = {c.name: c for c in checks}
    assert by_name["topic_review_valid"].ok is False, by_name
    assert "旧审核记录作废" in by_name["topic_review_valid"].detail, by_name


# ====================================================================
# 场景 6：官方通报被改写
# ====================================================================
def test_r14_06_rewritten_notice_is_rejected(queue):
    """通报正文被改写（且重算指纹）→ 证据链复核必须发现。"""
    task, _ = _seed_chain(queue)
    event_id = _rows(queue, "SELECT event_id FROM official_notices LIMIT 1")[0]["event_id"]

    new_excerpt = EXCERPT + "（补充：另有新的表述被追加，原文已被改写。）"
    _sql(queue, "UPDATE official_notices SET excerpt = ? WHERE event_id = ?",
         (new_excerpt, event_id))

    res = _gate(queue).check_by_task_id(task.task_id)
    assert "evidence_chain_valid" in _evidence_failed(res), _checks(res)


# ====================================================================
# 场景 7：证据被撤销（FINGERPRINT_STALE）
# ====================================================================
def test_r14_07_revoked_evidence_is_rejected(queue):
    """进入 READY **之后**证据被标记作废 → 发布前仍必须拒绝。

    这正是 R-14 要堵的时序缺口：``update_status`` 只在进 SELECTED 时查一次，
    之后再没人查。
    """
    task, _ = _seed_chain(queue)

    # 对照：撤销前证据层是全绿的
    before = _checks(_gate(queue).check_by_task_id(task.task_id))
    assert before["evidence_chain_valid"].ok is True, before["evidence_chain_valid"].detail
    assert task.status == st.READY

    # 撤销：把现有证据记录标成 FINGERPRINT_STALE（指纹迁移语义）
    _sql(queue, "UPDATE official_evidence SET verification_result = "
                "'FINGERPRINT_STALE' WHERE task_id = ?", (task.task_id,))
    rows = _evidence_rows(queue, task.task_id)
    assert rows and all(r["verification_result"] == "FINGERPRINT_STALE"
                        for r in rows), rows

    after = _checks(_gate(queue).check_by_task_id(task.task_id))
    assert after["evidence_chain_valid"].ok is False, after["evidence_chain_valid"].detail
    assert ("作废" in after["evidence_chain_valid"].detail
            or "FINGERPRINT_STALE" in after["evidence_chain_valid"].detail), \
        after["evidence_chain_valid"].detail

    # 任务状态没变 —— 证明拒绝来自"重新复核"，不是"状态变成别的"
    assert queue.get_task(task.task_id).status == st.READY


# ====================================================================
# 场景 8：长期封签被破坏
# ====================================================================
def test_r14_08_broken_attestation_is_rejected(queue):
    """长期封签被替换成伪造值 → HMAC 验不过 → 拒绝。"""
    task, _ = _seed_chain(queue)
    rows = _evidence_rows(queue, task.task_id)
    assert rows, "前置条件不成立：没有证据关联记录"

    detail = json.loads(rows[0]["detail_json"] or "{}")
    assert detail.get("notice_attestation"), \
        f"前置条件不成立：证据记录没有长期封签 {list(detail)}"

    detail["notice_attestation"] = (f"{trust.SEAL_VERSION}:{trust.SEAL_KIND_ATTEST}:"
                                    "deadbeef:" + "0" * 64)
    _sql(queue, "UPDATE official_evidence SET detail_json = ? WHERE evidence_id = ?",
         (json.dumps(detail, ensure_ascii=False), rows[0]["evidence_id"]))

    res = _gate(queue).check_by_task_id(task.task_id)
    assert "evidence_chain_valid" in _evidence_failed(res), _checks(res)
    assert "封签" in _checks(res)["evidence_chain_valid"].detail, \
        _checks(res)["evidence_chain_valid"].detail


# ====================================================================
# 场景 9：官方通报被从库里删除
# ====================================================================
def test_r14_09_deleted_notice_is_rejected(queue):
    """通报记录被删掉（例如被"撤回"）→ 证据链断 → 拒绝。"""
    task, _ = _seed_chain(queue)
    _sql(queue, "DELETE FROM official_notices")

    res = _gate(queue).check_by_task_id(task.task_id)
    assert "evidence_chain_valid" in _evidence_failed(res), _checks(res)


# ====================================================================
# 场景 10：签名密钥不可用
# ====================================================================
def test_r14_10_unavailable_seal_key_is_rejected(tmp_path, monkeypatch):
    """封签密钥不可用 → 第七项判据不通过。

    密钥没了，"长期封签"这一层就整个失效：既签不出新的，也验不了旧的。
    此时放行等于把证据链降级成"谁都能写的字段"。
    """
    import base64

    from ttauto.queue import TaskQueue

    q = TaskQueue(tmp_path / "q10.db")
    q.init_db()
    task, _ = _seed_chain(q)

    # 把密钥目录换成一个"含明文材料"的目录 → load 必然失败
    bad = tmp_path / "badseal"
    bad.mkdir()
    (bad / "seal.key.json").write_text(json.dumps({
        "format": seal_key.KEY_FORMAT,
        "protection": "dpapi-user",
        "active": {"kid": seal_key.key_id(b"\x01" * 32),
                   "material": "raw:" + base64.b64encode(b"\x01" * 32).decode()},
        "retired": [], "created_at": "", "rotated_at": "",
    }), encoding="utf-8")
    monkeypatch.setenv(seal_key.ENV_KEY_DIR, str(bad))
    monkeypatch.delenv(seal_key.ENV_KEY_FILE, raising=False)
    seal_key.reset_cache()
    try:
        assert seal_key.status()["available"] is False, "前置条件不成立：密钥竟可用"
        res = _gate(q).check_by_task_id(task.task_id)
        assert "seal_key_available" in _evidence_failed(res), _checks(res)
    finally:
        seal_key.reset_cache()


# ====================================================================
# 场景 11：调用方自报的布尔与证据一律不作数
# ====================================================================
def test_r14_11_self_reported_evidence_is_not_trusted(queue):
    """``check()`` 不接受自报 ``trusted``；payload 里的布尔字段也不进闸门。"""
    from content_quality import release_gate as rg

    task, _ = _seed_chain(queue)

    # ① 直接调 check(trusted=True) 必须被拒（否则闸门替调用方背书）
    with pytest.raises(PermissionError):
        _gate(queue).check(content_id=task.task_id, content_sha256="deadbeef",
                           task_status="READY", trusted=True)

    # ② 场景 3 已证明"记录里的 PASS 不是充分条件"；这里再证明
    #    "记录里的 evidence_verified 单个布尔也不是充分条件"：
    #    把它设成 True 但把证据记录撤掉，仍必须拒绝。
    _sql(queue, "UPDATE topic_reviews SET evidence_verified = 1 WHERE task_id = ?",
         (task.task_id,))
    _sql(queue, "DELETE FROM official_evidence")
    res = _gate(queue).check_by_task_id(task.task_id)
    assert "evidence_chain_valid" in _evidence_failed(res), _checks(res)
    assert _checks(res)["evidence_chain_valid"].ok is False

    # ③ 闸门结果必须标记为可信路径产出（发布器据此判断）
    assert res.trusted is True
    assert rg._TRUSTED_TOKEN is not None


# ====================================================================
# 场景 12：发布器链路 —— 闸门确实长在真实发布入口上
# ====================================================================
def test_r14_12_publisher_chain_is_blocked_by_evidence(queue):
    """``ToutiaoPublisher.publish()`` → ``check_by_task_id`` → 证据层，拒绝可归因。

    不调用任何真实发布服务：本项目的发布通道本来就没打通，
    ``publish()`` 在闸门之后必然抛 ``PublishBlockedError``。这里检查的是
    **拒绝原因归属于证据层**，而不是"反正都抛错"。

    注意（V4.2-A.4 / N-2 后）：``_enforce_release_gate`` 已经把**完整**
    ``result.reasons`` 拼进异常消息并挂到异常对象的 ``.reasons`` 上，
    不再只给前 5 条。所以这里既可以直接看闸门结果的完整 reasons，
    也可以核对异常消息 —— 两条路径现在应当一致。
    """
    from ttauto.publisher import PublishBlockedError, ToutiaoPublisher
    from ttauto.writer import MICRO_POST

    task, _ = _seed_chain(queue)
    _sql(queue, "UPDATE official_evidence SET verification_result = "
                "'FINGERPRINT_STALE' WHERE task_id = ?", (task.task_id,))

    gate = _gate(queue)
    pub = ToutiaoPublisher(enabled=False, gate=gate, task_queue=queue)
    with pytest.raises(PublishBlockedError):
        pub.publish(MICRO_POST, {"task_id": task.task_id})

    res = gate.check_by_task_id(task.task_id)
    ev = [r for r in res.reasons if r.startswith("evidence_chain_valid")]
    assert ev, f"证据层没有参与终判：{res.reasons}"
    assert "作废" in ev[0] or "FINGERPRINT_STALE" in ev[0], ev[0]
    # 未被截断的完整原因里必须有它 —— 证明发布器走的就是这条判定
    assert any("evidence_chain_valid" in r for r in res.reasons)


def test_r14_13_publisher_still_blocks_when_evidence_ok(queue):
    """对照：证据层全绿时，发布器**仍然**拒绝（通道未打通）——

    说明 R-14 没有把"证据通过"变成"可以发布"，两者是不同层级的事。
    """
    from ttauto.publisher import PublishBlockedError, ToutiaoPublisher
    from ttauto.writer import MICRO_POST

    task, _ = _seed_chain(queue)
    pub = ToutiaoPublisher(enabled=False, gate=_gate(queue), task_queue=queue)
    with pytest.raises(PublishBlockedError) as ei:
        pub.publish(MICRO_POST, {"task_id": task.task_id})
    msg = str(ei.value)
    assert "evidence_chain_valid" not in msg, f"证据层不该是拒绝原因：{msg}"
    assert "publisher.enabled=false" in msg or "放行闸门拒绝" in msg, msg


# ====================================================================
# 场景 14：非公共事件不被误杀
# ====================================================================
def test_r14_14_non_public_event_is_not_over_blocked(queue):
    """普通新闻不该被要求"有部委通报"——那是误杀，不是安全。"""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone(timedelta(hours=8)))
    title = "王曼昱横扫佐藤瞳夺冠"
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=f"r14-sport-{now.timestamp()}", title=title,
        source=TRUSTED_SOURCE, source_url=TRUSTED_URL, trend_id="tr-sport",
        payload={"title": title, "source": TRUSTED_SOURCE,
                 "adapter_key": TRUSTED_ADAPTER, "source_url": TRUSTED_URL,
                 "trend_id": "tr-sport", "hot_value": 1, "rank": 1,
                 "collected_at": now.isoformat(), "extra": {}},
        status=st.READY,
    )
    assert pec.assess_public_event(title).requires_evidence is False

    checks = {c.name: c for c in
              _gate(queue)._final_evidence_review(task, tid=task.task_id)}
    assert checks["topic_review_present"].ok is True, checks
    assert "非公共事件" in checks["topic_review_present"].detail
    assert checks["seal_key_available"].ok is True, \
        checks["seal_key_available"].detail
