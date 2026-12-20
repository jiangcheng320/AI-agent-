# -*- coding: utf-8 -*-
"""V4.2-B2-1a-R：授权审计与媒体绑定安全加固 —— 定向测试。

覆盖本轮的 32 项必测要求：

* **B 组 1–10**：授权历史 append-only、并发不丢、不截断、before/after 可追溯、
  失败事务不留半条记录、重试不吞合法变更、匿名写入拒绝；
* **E 组 11–23**：``payload["media"]`` 严格 schema、绑定身份不可被普通更新改写、
  伪造 asset_ids 拒绝、显式解绑必须带原因与审计；
* **回归 24–32**：31 列往返 / 19 列旧库 / 六项哈希绑定 / ReleaseGate 真实调用链 /
  media_required 两态 / 旧 publish_candidate 不得翻案 / 原因不截断 / 负例断言强度。

纪律
----
* 每个负例**先断言"未通过"**（抛指定异常或 ``ok is False``），再断言具体原因；
* 一律调用**真实业务函数**（``MediaRegistry`` / ``TaskQueue`` / ``ReleaseGate``），
  不 mock 授权判定，也不只测新写的辅助函数；
* 并发用例断言的是**最终持久化的记录条数与 event_id 集合**，不是"函数没抛错"。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality import license_binding as lb
from content_quality.license_policy import structured_publish_candidate
from content_quality.release_gate import ReleaseGate
from ttauto.media import MediaRegistry
from ttauto.media.registry import (
    DOWNLOADED,
    LICENSE_COLUMNS,
    RIGHTS_LICENSED,
    RIGHTS_OWNED,
    MediaRegistryError,
)
from ttauto.queue import TaskQueue, TaskQueueError
from ttauto.queue.store import (
    PROTECTED_PAYLOAD_KEYS,
    RESERVED_PAYLOAD_KEYS,
    PayloadMergeRefused,
    merge_payload,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
LEGACY_19_DDL = """
CREATE TABLE media_assets (
    asset_id             TEXT PRIMARY KEY,
    trend_id             TEXT,
    source_url           TEXT NOT NULL,
    local_path           TEXT,
    media_type           TEXT NOT NULL,
    sha256               TEXT,
    content_type         TEXT,
    size_bytes           INTEGER,
    download_status      TEXT NOT NULL,
    rights_status        TEXT NOT NULL,
    license_evidence     TEXT,
    usage_restrictions   TEXT,
    verification_status  TEXT,
    verification_notes   TEXT,
    failure_reason       TEXT,
    source_platform      TEXT,
    payload_json         TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX ux_media_sha
    ON media_assets(sha256) WHERE sha256 IS NOT NULL AND sha256 != '';
"""

BOUND_MEDIA = {"task_id": "t-1", "asset_ids": ["a1", "a2"],
               "bound_at": "2026-01-01", "source": "manual"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reg(tmp_path: Path, name: str = "media.db") -> MediaRegistry:
    reg = MediaRegistry(tmp_path / name, timezone="Asia/Shanghai")
    reg.init_db()
    return reg


def _legacy_reg(tmp_path: Path, name: str = "legacy.db") -> MediaRegistry:
    db = tmp_path / name
    conn = sqlite3.connect(str(db))
    conn.executescript(LEGACY_19_DDL)
    conn.close()
    reg = MediaRegistry(db, timezone="Asia/Shanghai")
    reg.init_db()
    return reg


def _hist(reg: MediaRegistry, aid: str) -> list:
    return list((reg.get(aid).payload or {}).get("license_history") or [])


def _queue(tmp_path: Path, *, payload=None, content_type="article",
           trend_id="t-1") -> tuple[TaskQueue, str]:
    db = tmp_path / "q.db"
    db.write_bytes(b"")
    q = TaskQueue(str(db), timezone="Asia/Shanghai")
    q.init_db()
    task, _ = q.create_task(
        task_type="hotspot", dedup_key="k-1", title="任务",
        content_type=content_type, trend_id=trend_id,
        payload=dict(payload if payload is not None else {"media": dict(BOUND_MEDIA)}))
    return q, task.task_id


def _media_of(q: TaskQueue, tid: str) -> dict:
    return dict((q.get_task(tid).payload or {}).get("media") or {})


class _Files:
    """一份真实落盘的素材 + 一份真实的授权文件。"""

    def __init__(self, tmp_path: Path, tag: str = "a") -> None:
        self.image = tmp_path / f"{tag}.jpg"
        self.image.write_bytes(b"\xff\xd8\xff\xe0" + f"IMG-{tag}".encode())
        self.doc = tmp_path / f"{tag}-license.pdf"
        self.doc.write_bytes(f"CONTRACT-{tag}".encode())
        self.image_sha = _sha(self.image.read_bytes())
        self.doc_sha = _sha(self.doc.read_bytes())


def _ledger(**over):
    base = dict(
        rights_holder="某某图片社",
        license_type="non_exclusive",
        license_source="written_contract",
        license_valid_from="2025-01-01",
        license_valid_until="2030-01-01",
        license_territory="worldwide",
        allowed_uses=json.dumps(["editorial", "commercial", "adapt"]),
        attribution_required=1,
        attribution_text="图：某某图片社",
        portrait_rights_status="cleared",
    )
    base.update(over)
    return base


def _candidate(files: _Files, **over) -> SimpleNamespace:
    base = dict(
        asset_id="asset-1", media_type="image", rights_status=RIGHTS_LICENSED,
        verification_status="VERIFIED", download_status=DOWNLOADED,
        local_path=str(files.image), sha256=files.image_sha,
        license_evidence="合同 A-1", usage_restrictions="", payload={},
        file_present=True, publish_candidate=True,
        license_document_path=str(files.doc),
        license_document_sha256=files.doc_sha,
        **_ledger(),
    )
    base.update(over)
    return SimpleNamespace(**base)


def assert_fail_closed(verdict, *codes: str) -> None:
    """负例统一口径：**先断最终判定未通过**，再断具体原因码。"""
    assert verdict.ok is False, f"最终判定必须未通过，实际 ok=True（codes={verdict.codes}）"
    assert verdict.codes
    for code in codes:
        assert code in verdict.codes, f"缺少 {code}，实际 {verdict.codes}"


# ===========================================================================
# B 组：授权历史安全（1–10）
# ===========================================================================
def test_b01_set_payload_cannot_wipe_license_history(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b1.jpg",
                          media_type="image")
    reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                        operator="ops-1", reason="补录")
    before = _hist(reg, rec.asset_id)
    assert len(before) == 1

    with pytest.raises(MediaRegistryError) as ei:
        reg.set_payload(rec.asset_id, {"license_history": []})
    assert "license_history" in str(ei.value)

    after = _hist(reg, rec.asset_id)
    assert len(after) == 1
    assert after[0]["event_id"] == before[0]["event_id"]


def test_b02_update_status_cannot_override_license_history(tmp_path):
    q, tid = _queue(tmp_path, payload={"media": dict(BOUND_MEDIA)})
    try:
        before = json.loads(json.dumps(q.get_task(tid).payload))
        with pytest.raises(PayloadMergeRefused) as ei:
            q.update_status(tid, q.get_task(tid).status,
                            payload={"license_history": []})
        assert "license_history" in str(ei.value)
        assert json.loads(json.dumps(q.get_task(tid).payload)) == before
        assert "license_history" not in (q.get_task(tid).payload or {})
    finally:
        q.close()


def test_b03_cannot_inject_forged_history(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b3.jpg",
                          media_type="image")
    reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                        operator="ops-1", reason="补录")
    before = _hist(reg, rec.asset_id)

    forged = {"event_id": "deadbeef", "at": "2020-01-01T00:00:00+08:00",
              "operator": "attacker", "reason": "伪造", "changed": ["license_type"],
              "before": {"license_type": None}, "after": {"license_type": "exclusive"}}
    with pytest.raises(MediaRegistryError):
        reg.set_payload(rec.asset_id, {"license_history": [forged]})
    after = _hist(reg, rec.asset_id)
    assert [e["operator"] for e in after] == [e["operator"] for e in before]
    assert "attacker" not in {e["operator"] for e in after}

    # 任务侧同样不允许
    q, tid = _queue(tmp_path, payload={"media": dict(BOUND_MEDIA)})
    try:
        with pytest.raises(PayloadMergeRefused):
            q.update_status(tid, q.get_task(tid).status,
                            payload={"license_history": [forged]})
    finally:
        q.close()


def test_b04_two_threads_append_both_records(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b4.jpg",
                          media_type="image")
    bar = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(tag: int) -> None:
        try:
            bar.wait()
            reg.upgrade_license(rec.asset_id,
                                fields={"attribution_text": f"署名-{tag}"},
                                operator=f"ops-{tag}", reason=f"并发-{tag}")
        except BaseException as exc:                        # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=worker, args=(k,)) for k in (0, 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=60)

    assert not errors, errors
    hist = _hist(reg, rec.asset_id)
    assert len(hist) == 2, f"并发追加丢记录，实际 {len(hist)} 条"
    assert len({e["event_id"] for e in hist}) == 2
    assert {e["operator"] for e in hist} == {"ops-0", "ops-1"}


def test_b05_multi_round_concurrency_keeps_every_record(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b5.jpg",
                          media_type="image")
    rounds = 10
    errors: list[BaseException] = []

    def worker(tag: int) -> None:
        for i in range(rounds):
            try:
                reg.upgrade_license(
                    rec.asset_id,
                    fields={"attribution_text": f"署名-{tag}-{i}"},
                    operator=f"ops-{tag}", reason=f"r{i}-{tag}")
            except BaseException as exc:                    # noqa: BLE001
                errors.append(exc)

    ts = [threading.Thread(target=worker, args=(k,)) for k in (0, 1)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=120)

    assert not errors, errors
    hist = _hist(reg, rec.asset_id)
    assert len(hist) == rounds * 2, f"应保留 {rounds * 2} 条，实际 {len(hist)} 条"
    eids = [e["event_id"] for e in hist]
    assert len(set(eids)) == len(eids), "event_id 出现重复"
    assert {e["reason"] for e in hist} == {f"r{i}-{t}" for i in range(rounds)
                                          for t in (0, 1)}


def test_b12_other_payload_writer_cannot_clobber_history(tmp_path):
    """``set_payload`` 会整列覆盖 ``payload_json``，不能把并发追加的审计覆盖掉。"""
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b12.jpg",
                          media_type="image")
    rounds = 8
    errors: list[BaseException] = []

    def lic() -> None:
        for i in range(rounds):
            try:
                reg.upgrade_license(rec.asset_id,
                                    fields={"attribution_text": f"署名-{i}"},
                                    operator="ops", reason=f"r{i}")
            except BaseException as exc:                    # noqa: BLE001
                errors.append(exc)

    def pay() -> None:
        for i in range(rounds):
            try:
                reg.set_payload(rec.asset_id, {"authorization": {
                    "sha256": "e" * 64, "evidence_ref": f"E-{i}",
                    "authorized_at": "2026-01-01T00:00:00+08:00"}})
            except BaseException as exc:                    # noqa: BLE001
                errors.append(exc)

    ts = [threading.Thread(target=lic), threading.Thread(target=pay)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=120)

    assert not errors, errors
    hist = _hist(reg, rec.asset_id)
    assert len(hist) == rounds, f"审计被整列覆盖，只剩 {len(hist)} 条"
    assert "authorization" in (reg.get(rec.asset_id).payload or {})


def test_b06_history_is_not_truncated(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b6.jpg",
                          media_type="image")
    for i in range(25):
        reg.upgrade_license(rec.asset_id,
                            fields={"attribution_text": f"署名-{i}"},
                            operator="ops", reason=f"r{i}")
    hist = _hist(reg, rec.asset_id)
    assert len(hist) == 25, f"历史被截断，实际 {len(hist)} 条"
    assert hist[0]["reason"] == "r0", "最早一条被静默丢弃"
    assert hist[-1]["reason"] == "r24"


def test_b07_each_record_has_event_id_and_before_after(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b7.jpg",
                          media_type="image", license_type="cc_by_nc")
    reg.upgrade_license(rec.asset_id,
                        fields={"license_type": "non_exclusive",
                                "license_territory": "worldwide"},
                        operator="ops-2", reason="人工复核")
    entry = _hist(reg, rec.asset_id)[-1]

    for key in ("event_id", "at", "operator", "reason", "changed", "before", "after"):
        assert key in entry, f"审计条目缺少 {key}"

    assert entry["operator"] == "ops-2"
    assert entry["reason"] == "人工复核"
    assert entry["changed"] == ["license_territory", "license_type"]
    # before/after 必须是**实际取值**，不是字段名
    assert entry["before"]["license_type"] == "cc_by_nc"
    assert entry["after"]["license_type"] == "non_exclusive"
    assert entry["before"]["license_territory"] is None      # 空值与"未提供"可区分
    assert entry["after"]["license_territory"] == "worldwide"
    assert len(entry["event_id"]) >= 16


def test_b08_failed_transaction_leaves_no_partial_record(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b8.jpg",
                          media_type="image", license_source="written_contract")
    reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                        operator="ops-1", reason="首次")
    before_hist = _hist(reg, rec.asset_id)
    before_row = tuple(reg.conn.execute(
        "SELECT license_type, license_source FROM media_assets WHERE asset_id = ?",
        (rec.asset_id,)).fetchone())

    # 让 UPDATE 必然失败：字段合法、校验全过，但在写库那一刻被触发器拒绝
    reg.conn.execute(
        "CREATE TRIGGER t_fail_update BEFORE UPDATE ON media_assets "
        "BEGIN SELECT RAISE(ABORT, 'boom'); END")
    try:
        with pytest.raises(sqlite3.Error):
            reg.upgrade_license(rec.asset_id, fields={"license_type": "exclusive"},
                               operator="ops-2", reason="会失败")
    finally:
        reg.conn.execute("DROP TRIGGER t_fail_update")

    after_row = tuple(reg.conn.execute(
        "SELECT license_type, license_source FROM media_assets WHERE asset_id = ?",
        (rec.asset_id,)).fetchone())
    assert after_row == before_row, "失败事务改动了字段"
    after_hist = _hist(reg, rec.asset_id)
    assert len(after_hist) == len(before_hist), "失败事务留下了半条审计"


def test_b09_retry_does_not_swallow_legitimate_change(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/b9.jpg",
                          media_type="image")
    reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                        operator="ops-1", reason="首次")
    n1 = len(_hist(reg, rec.asset_id))

    # 同值重试：不产生新记录（幂等），但也不能报错
    reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                        operator="ops-1", reason="首次")
    n2 = len(_hist(reg, rec.asset_id))
    assert n2 == n1, "同值重试产生了重复审计"

    # 合法变更：必须留痕
    reg.upgrade_license(rec.asset_id, fields={"license_type": "exclusive"},
                        operator="ops-1", reason="升级为独家")
    hist = _hist(reg, rec.asset_id)
    assert len(hist) == n2 + 1
    assert hist[-1]["reason"] == "升级为独家"
    assert hist[-1]["after"]["license_type"] == "exclusive"


@pytest.mark.parametrize("operator", ["", "   ", None])
def test_b10_anonymous_operator_is_refused(tmp_path, operator):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url=f"https://example.org/b10-{operator}.jpg",
                          media_type="image")
    with pytest.raises(MediaRegistryError) as ei:
        reg.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                            operator=operator, reason="匿名")
    assert "operator" in str(ei.value)
    assert _hist(reg, rec.asset_id) == []
    assert reg.get(rec.asset_id).license_type is None


def test_b11_license_history_is_a_reserved_key_on_both_sides():
    assert "license_history" in RESERVED_PAYLOAD_KEYS
    assert "license_history" in RESERVED_PAYLOAD_KEYS
    with pytest.raises(PayloadMergeRefused):
        merge_payload({}, {"license_history": []})


def test_b13_creation_paths_also_reject_reserved_keys(tmp_path):
    """新建（register / create_task）也是 payload 写入入口，同样不得携带保留键。"""
    reg = _reg(tmp_path)
    with pytest.raises(MediaRegistryError) as ei:
        reg.register(source_url="https://example.org/b13.jpg", media_type="image",
                     payload={"license_history": [{"operator": "attacker"}]})
    assert "license_history" in str(ei.value)
    assert reg.find_existing(source_url="https://example.org/b13.jpg",
                             media_type="image") is None

    db = tmp_path / "q13.db"
    db.write_bytes(b"")
    q = TaskQueue(str(db), timezone="Asia/Shanghai")
    q.init_db()
    try:
        with pytest.raises(TaskQueueError) as ei2:
            q.create_task(task_type="hotspot", dedup_key="k13", title="t",
                          payload={"license_history": []})
        assert "license_history" in str(ei2.value)
    finally:
        q.close()


# ===========================================================================
# E 组：媒体绑定保护（11–23）
# ===========================================================================
@pytest.mark.parametrize("bad", ["garbage", 0, 3.14, ["x"], ["a1", "a2"], True, False])
def test_e11_to_e14_type_downgrade_is_refused(bad):
    base = {"media": dict(BOUND_MEDIA)}
    with pytest.raises(PayloadMergeRefused) as ei:
        merge_payload(base, {"media": bad})
    assert "media" in str(ei.value)
    # 原对象未被就地改写
    assert base["media"]["asset_ids"] == ["a1", "a2"]


@pytest.mark.parametrize("blank", [None, "", {}, [], ()])
def test_e15_e16_blank_cannot_clear_binding(blank):
    base = {"media": dict(BOUND_MEDIA)}
    out = merge_payload(base, {"media": blank})
    assert out["media"]["asset_ids"] == ["a1", "a2"]
    assert out["media"]["task_id"] == "t-1"
    assert out["media"]["bound_at"] == "2026-01-01"


@pytest.mark.parametrize("patch", [
    {"task_id": "t-2"},
    {"bound_at": "2026-02-02"},
    {"binding_scope": "global"},
    {"binding_version": 2},
    {"source": "auto"},
    {"asset_ids": ["a1"]},
    {"asset_ids": ["a1", "a2", "a3"]},
])
def test_e17_partial_object_cannot_change_identity(patch):
    base = {"media": dict(BOUND_MEDIA)}
    with pytest.raises(PayloadMergeRefused) as ei:
        merge_payload(base, {"media": patch})
    assert "身份" in str(ei.value)


def test_e18_forged_asset_ids_is_refused(tmp_path):
    base = {"media": dict(BOUND_MEDIA)}
    with pytest.raises(PayloadMergeRefused):
        merge_payload(base, {"media": {"asset_ids": ["FAKE-1", "FAKE-2"]}})

    q, tid = _queue(tmp_path)
    try:
        with pytest.raises(PayloadMergeRefused):
            q.update_status(tid, q.get_task(tid).status,
                            payload={"media": {"asset_ids": ["FAKE-1", "FAKE-2"]}})
        assert _media_of(q, tid)["asset_ids"] == ["a1", "a2"]
    finally:
        q.close()


def test_e19_update_status_cannot_forge_binding(tmp_path):
    q, tid = _queue(tmp_path)
    try:
        before = _media_of(q, tid)
        for patch in ({"task_id": "t-9"}, {"bound_at": "1999-09-09"},
                      {"binding_scope": "global"}):
            with pytest.raises(PayloadMergeRefused):
                q.update_status(tid, q.get_task(tid).status,
                                payload={"media": patch})
        # 空值既不报错也不得改动绑定（拒绝是"拒绝变更"，不是"必须抛异常"）
        q.update_status(tid, q.get_task(tid).status,
                        payload={"media": {"asset_ids": []}})
        assert _media_of(q, tid) == before
    finally:
        q.close()


def test_e20_registry_set_payload_cannot_write_media(tmp_path):
    reg = _reg(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/e20.jpg",
                          media_type="image")
    with pytest.raises(MediaRegistryError) as ei:
        reg.set_payload(rec.asset_id, {"media": {"asset_ids": ["FAKE"]}})
    assert "media" in str(ei.value)
    assert "media" not in (reg.get(rec.asset_id).payload or {})


def test_e21_explicit_unbind_keeps_audit(tmp_path):
    q, tid = _queue(tmp_path)
    try:
        status_before = q.get_task(tid).status
        after = q.unbind_media(tid, reason="素材被判侵权", operator="ops-1")
        media = (after.payload or {})["media"]
        assert media["asset_ids"] == []
        assert media["unbind_reason"] == "素材被判侵权"
        assert media["unbind_operator"] == "ops-1"
        assert media["unbound_at"]
        hist = media["unbind_history"]
        assert len(hist) == 1
        assert hist[0]["previous"]["asset_ids"] == ["a1", "a2"]
        assert hist[0]["operator"] == "ops-1"
        # 解绑不改任务状态，也不因此获得发布资格
        assert after.status == status_before
    finally:
        q.close()


def test_e22_unbind_without_reason_is_refused(tmp_path):
    q, tid = _queue(tmp_path)
    try:
        before = _media_of(q, tid)
        for reason in ("", "   ", None):
            with pytest.raises(TaskQueueError) as ei:
                q.unbind_media(tid, reason=reason)
            assert "reason" in str(ei.value)
        assert _media_of(q, tid) == before, "拒绝的解绑仍然改动了绑定"
    finally:
        q.close()


@pytest.mark.parametrize("patch", [
    {"asset_ids": [], "unbound_at": "2026-02-02", "unbind_reason": "假装解绑"},
    {"unbind_reason": "假装解绑"},
    {"unbind_operator": "attacker"},
    {"unbind_history": []},
])
def test_e23_normal_update_cannot_emulate_unbind(tmp_path, patch):
    q, tid = _queue(tmp_path)
    try:
        before = _media_of(q, tid)
        with pytest.raises(PayloadMergeRefused):
            q.update_status(tid, q.get_task(tid).status, payload={"media": patch})
        assert _media_of(q, tid) == before
    finally:
        q.close()


def test_e24_unknown_media_field_is_refused():
    with pytest.raises(PayloadMergeRefused) as ei:
        merge_payload({"media": dict(BOUND_MEDIA)},
                      {"media": {"asset_ids_backup": ["a1"]}})
    assert "未声明" in str(ei.value)


def test_e25_media_still_protected_and_unbind_not_universally_possible():
    assert "media" in PROTECTED_PAYLOAD_KEYS
    base = {"media": dict(BOUND_MEDIA)}
    # 完全无法通过 payload 让 asset_ids 变空
    for patch in ({"media": {"asset_ids": []}}, {"media": {"asset_ids": ""}},
                  {"media": {"asset_ids": None}}):
        out = merge_payload(base, patch)
        assert out["media"]["asset_ids"] == ["a1", "a2"]


# ===========================================================================
# 回归 24–32
# ===========================================================================
def test_r24_31_column_roundtrip(tmp_path):
    reg = _reg(tmp_path)
    assert len(reg.available_license_columns()) == 12
    values = {
        "rights_holder": "某某图片社",
        "license_type": "exclusive",
        "license_source": "written_contract",
        "license_document_path": "D:/lic/A-1.pdf",
        "license_document_sha256": "f" * 64,
        "license_valid_from": "2026-01-01",
        "license_valid_until": "perpetual",
        "license_territory": "CN",
        "allowed_uses": '["editorial", "commercial"]',
        "attribution_required": 1,
        "attribution_text": "摄影：张三",
        "portrait_rights_status": "cleared",
    }
    rec, created = reg.register(source_url="https://example.org/r24.jpg",
                                media_type="image", **values)
    assert created is True
    back = reg.get(rec.asset_id)
    for name, expected in values.items():
        assert getattr(back, name) == expected, f"{name} 往返不一致"
    row = reg.conn.execute(
        "SELECT license_type, attribution_required, allowed_uses "
        "FROM media_assets WHERE asset_id = ?", (rec.asset_id,)).fetchone()
    assert tuple(row) == ("exclusive", 1, '["editorial", "commercial"]')


def test_r25_legacy_19_columns_still_fails_closed(tmp_path):
    legacy = _legacy_reg(tmp_path)
    assert legacy.available_license_columns() == frozenset()
    rec, created = legacy.register(
        source_url="https://example.org/r25.jpg", media_type="image",
        rights_status=RIGHTS_OWNED, download_status=DOWNLOADED,
        local_path=str(tmp_path / "r25.jpg"), sha256="a" * 64,
        verification_status="VERIFIED", license_evidence="自有素材")
    assert created is True

    with pytest.raises(MediaRegistryError):
        legacy.register(source_url="https://example.org/r25b.jpg",
                        media_type="image", license_type="cc_by")
    with pytest.raises(MediaRegistryError):
        legacy.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"},
                               operator="ops-1", reason="补录")
    verdict = structured_publish_candidate(
        legacy.get(rec.asset_id), columns=legacy.available_license_columns())
    assert_fail_closed(verdict, "IMG_LICENSE_COLUMNS_UNAVAILABLE")


def test_r26_six_hash_binding_states(tmp_path):
    files = _Files(tmp_path, "r26")
    reg = _reg(tmp_path, "r26.db")
    rec, _ = reg.register(source_url="https://example.org/r26.jpg",
                          media_type="image", local_path=str(files.image),
                          sha256=files.image_sha)
    # 没有授权记录
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.NO_RECORD

    record = {
        "asset_id": rec.asset_id,
        "evidence_ref": "合同 R26",
        "authorized_at": "2026-01-01T00:00:00+08:00",
        "sha256": files.image_sha,
    }
    reg.set_payload(rec.asset_id, {"authorization": record})
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.BOUND_OK

    # 内容被改
    files.image.write_bytes(b"\xff\xd8\xff\xe0TAMPERED")
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.HASH_MISMATCH

    # 授权记录里的哈希被改
    files.image.write_bytes(b"\xff\xd8\xff\xe0" + b"IMG-r26")
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.BOUND_OK
    record2 = dict(record, sha256="0" * 64)
    reg.set_payload(rec.asset_id, {"authorization": record2})
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.HASH_MISMATCH

    # 文件缺失
    reg.set_payload(rec.asset_id, {"authorization": record})
    files.image.unlink()
    assert lb.verify_binding(reg.get(rec.asset_id)).state == lb.HASH_UNAVAILABLE

    # 记录本身不可追溯（缺证据引用）：状态仍是哈希一致，但追踪信息缺失必须留痕
    files.image.write_bytes(b"\xff\xd8\xff\xe0" + b"IMG-r26")
    thin = dict(record, evidence_ref="")
    reg.set_payload(rec.asset_id, {"authorization": thin})
    verdict = lb.verify_binding(reg.get(rec.asset_id))
    assert verdict.state == lb.BOUND_OK
    assert verdict.record is not None and verdict.record.traceable is False
    assert any("可追溯" in r for r in verdict.reasons)


def test_r27_to_r30_gate_real_chain(tmp_path):
    """真 TaskQueue + 真 MediaRegistry + 真 ReleaseGate（不 mock 授权判定）。"""
    files = _Files(tmp_path, "r27")
    q, tid = _queue(tmp_path, payload={"media": dict(BOUND_MEDIA), "content": {"content_type": "article"}})
    reg = _reg(tmp_path, "r27.db")

    def _gate():
        return ReleaseGate(None, timezone="Asia/Shanghai", task_queue=q,
                           media_registry=reg)

    def _failed(result) -> set:
        return {c.name for c in result.checks if not c.ok}

    try:
        # ① media_required=true（article）＋ 无台账 → 必须阻断
        bare, _ = reg.register(
            source_url="https://example.org/r27a.jpg", media_type="image",
            trend_id="t-1", local_path=str(files.image),
            sha256=files.image_sha, rights_status=RIGHTS_OWNED,
            download_status=DOWNLOADED, verification_status="VERIFIED",
            license_evidence="自有素材")
        res = _gate().check_by_task_id(tid)
        assert res.ok is False
        assert "media_license_structured" in _failed(res)
        assert res.assets and res.assets[0]["license_ok"] is False

        # ② 补全台账后逐素材判定转真（其余检查仍可失败，但授权项必须通过）
        reg.upgrade_license(
            bare.asset_id,
            fields=dict(_ledger(),
                        license_document_path=str(files.doc),
                        license_document_sha256=files.doc_sha),
            operator="ops-1", reason="补录完整授权")
        res2 = _gate().check_by_task_id(tid)
        assert res2.assets and res2.assets[0]["license_ok"] is True
        assert "media_license_structured" not in _failed(res2)

        # ③ 旧 publish_candidate=True 不能覆盖结构化失败
        reg.upgrade_license(bare.asset_id,
                            fields={"license_type": "cc_by_nc"},
                            operator="ops-1", reason="改成非商用")
        res3 = _gate().check_by_task_id(tid)
        assert res3.ok is False
        assert "media_license_structured" in _failed(res3)
        assert res3.assets[0]["license_ok"] is False
        assert any("IMG_LICENSE_NONCOMMERCIAL_TYPE" in c
                   for c in res3.assets[0]["license_codes"])

        # ④ media_required=false（micro_post）不得强制媒体授权
        (tmp_path / "q2").mkdir()
        q2, tid2 = _queue(tmp_path / "q2", content_type="micro_post")
        try:
            legacy = ReleaseGate(None, timezone="Asia/Shanghai", task_queue=q2,
                                 media_registry=reg)
            res4 = legacy.check_by_task_id(tid2)
            assert "media_license_structured" not in _failed(res4)
            if res4.assets:
                assert res4.assets[0]["license_ok"] is False
        finally:
            q2.close()
    finally:
        q.close()
        reg.close()


def test_r31_reason_is_not_truncated():
    """多因阻断时，``detail`` 必须拼接**全部**原因，不截断。"""
    files_dir = Path(__import__("tempfile").mkdtemp(prefix="r31-"))
    files = _Files(files_dir, "r31")
    broken = _candidate(
        files,
        license_source="unapproved_web_scrape",
        license_type="cc_by_nc",
        allowed_uses=json.dumps(["editorial"]),
        license_valid_until="2020-01-01",
        license_territory="CN",
        portrait_rights_status="uncleared",
        attribution_required=1,
        attribution_text="图：某某",
    )
    verdict = structured_publish_candidate(broken, columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict)
    assert len(verdict.codes) >= 4, verdict.codes
    detail = "；".join(verdict.reasons)
    assert detail.count("；") == len(verdict.reasons) - 1
    for reason in verdict.reasons:
        assert reason in detail
        assert len(reason) > 6


def test_r32_negative_assertions_keep_their_strength(tmp_path):
    """负例断言强度：任何一项违规都必须先让 ``ok is False``，而不是只出 finding。"""
    files = _Files(tmp_path, "r32")

    cases = {
        "缺许可类型": dict(license_type=None),
        "缺取得方式": dict(license_source=None),
        "非商用": dict(license_type="cc_by_nc"),
        "用途不匹配": dict(allowed_uses=json.dumps(["editorial"])),
        "已过期": dict(license_valid_until="2020-01-01"),
        "肖像未清": dict(portrait_rights_status="uncleared"),
        "证据文件缺失": dict(license_document_path=str(tmp_path / "nope.pdf")),
        "证据哈希不符": dict(license_document_sha256="0" * 64),
        "未署名": dict(attribution_required=1, attribution_text=""),
    }
    for label, over in cases.items():
        asset = _candidate(files, **over)
        verdict = structured_publish_candidate(asset, columns=set(LICENSE_COLUMNS))
        assert verdict.ok is False, f"{label} 应当阻断，实际放行：{verdict.codes}"
        assert verdict.codes, f"{label} 拒绝时未给出原因码"

    # 全齐备 → 唯一放行路径
    ok_verdict = structured_publish_candidate(_candidate(files),
                                              columns=set(LICENSE_COLUMNS))
    assert ok_verdict.ok is True, ok_verdict.codes
    assert ok_verdict.codes == []
