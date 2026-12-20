"""V4.2-B2-1a：媒体授权字段接线 —— 19 项必测场景。

测试纪律（本轮指令第九节）
--------------------------
* **每个负例都断言"最终判定未通过"**，而不只是"出现了某个 finding" ——
  finding 出现但结论仍放行，等于规则没生效。
* 正例必须有**完整证据**，不靠"缺字段恰好没被检查"通过。
* 19 列旧结构单独覆盖：它能"结构兼容"地读写基础字段，但**不能**保存授权台账，
  因此任何依赖授权台账的放行都必须失败关闭。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from content_quality import release_gate as rg
from content_quality.license_policy import structured_publish_candidate
from content_quality.release_gate import ReleaseGate
from ttauto.media import MediaRegistry
from ttauto.media.registry import (
    DOWNLOADED,
    LICENSE_COLUMNS,
    RIGHTS_LICENSED,
    RIGHTS_OWNED,
    RIGHTS_UNKNOWN,
    MediaRegistryError,
)
from ttauto.queue import TaskQueue, TaskQueueError
from ttauto.queue.store import (
    PROTECTED_PAYLOAD_KEYS,
    PayloadMergeRefused,
    merge_payload,
)

# ---------------------------------------------------------------------------
# 夹具工具
# ---------------------------------------------------------------------------
#: V3.3 迁移**之前**的生产结构：只有 19 列，没有任何授权台账列。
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


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_registry(tmp_path: Path, *, license_columns: bool = True,
                  name: str = "media.db") -> MediaRegistry:
    """建库。``license_columns=False`` 时先以 19 列旧结构建表。"""
    db = tmp_path / name
    if not license_columns:
        conn = sqlite3.connect(str(db))
        conn.executescript(LEGACY_19_DDL)
        conn.close()
    reg = MediaRegistry(db, timezone="Asia/Shanghai")
    reg.init_db()
    return reg


class _Media:
    """一份真实落盘的素材 + 一份可校验的授权文件。"""

    def __init__(self, tmp_path: Path, tag: str = "a") -> None:
        self.image = tmp_path / f"{tag}.jpg"
        self.image.write_bytes(b"\xff\xd8\xff\xe0" + f"IMAGE-{tag}".encode())
        self.doc = tmp_path / f"{tag}-license.txt"
        self.doc.write_bytes(f"CONTRACT-{tag}".encode())
        self.image_sha = _sha(self.image.read_bytes())
        self.doc_sha = _sha(self.doc.read_bytes())


def _ledger(**over):
    """一份完整的、可放行的结构化授权台账。"""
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


def _asset(media: _Media, **over) -> SimpleNamespace:
    """内存里的素材替身（字段与 MediaAssetRecord 对齐）。

    默认给一份**完整台账**并令 ``publish_candidate=True``：正向用例必须靠
    "证据齐全"通过，而不是靠"缺字段恰好没被检查"。
    """
    base = dict(
        asset_id="asset-1", media_type="image", rights_status=RIGHTS_LICENSED,
        verification_status="VERIFIED", download_status=DOWNLOADED,
        local_path=str(media.image), sha256=media.image_sha,
        license_evidence="合同 A-1", usage_restrictions="",
        source_url="https://example.org/a.jpg", payload={},
        file_present=True, publish_candidate=True,
        license_document_path=str(media.doc),
        license_document_sha256=media.doc_sha,
        **_ledger(),
    )
    base.update(over)
    return SimpleNamespace(**base)


def assert_fail_closed(verdict, *expected_codes: str) -> None:
    """负例统一断言：**最终判定必须未通过**，且原因里包含指定码。"""
    assert verdict.ok is False, f"最终判定必须未通过，实际 ok=True（codes={verdict.codes}）"
    assert verdict.codes, "拒绝必须给出具体原因码"
    for code in expected_codes:
        assert code in verdict.codes, f"缺少 {code}，实际 {verdict.codes}"


# ---------------------------------------------------------------------------
# ① 31 列完整读写：12 字段逐字节往返
# ---------------------------------------------------------------------------
def test_t01_full_license_roundtrip_on_31_columns(tmp_path):
    reg = make_registry(tmp_path)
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
        "attribution_text": "摄影：张三 / 某某图片社",
        "portrait_rights_status": "cleared",
    }
    rec, created = reg.register(
        source_url="https://example.org/rt.jpg", media_type="image", **values)
    assert created is True

    back = reg.get(rec.asset_id)
    for name, expected in values.items():
        assert getattr(back, name) == expected, f"{name} 往返不一致"
    assert back.license_ledger_present is True

    # to_dict 也必须带上这 12 个字段（否则下游只能从对象上摸属性）
    d = back.to_dict()
    for name in LICENSE_COLUMNS:
        assert name in d

    # 落库确实是原值，不是内存里的假象
    row = reg.conn.execute(
        "SELECT license_type, attribution_required, allowed_uses "
        "FROM media_assets WHERE asset_id = ?", (rec.asset_id,)).fetchone()
    assert tuple(row) == ("exclusive", 1, '["editorial", "commercial"]')


def test_t01b_upgrade_license_is_the_only_write_path_and_keeps_audit(tmp_path):
    reg = make_registry(tmp_path)
    rec, _ = reg.register(source_url="https://example.org/u.jpg", media_type="image")
    assert rec.license_type is None

    updated = reg.upgrade_license(
        rec.asset_id, fields={"license_type": "cc_by", "license_source": "purchase"},
        operator="ops-1", reason="补录授权")
    assert updated.license_type == "cc_by"
    assert updated.rights_status == RIGHTS_UNKNOWN          # 补台账 ≠ 改权益结论

    history = (reg.get(rec.asset_id).payload or {}).get("license_history")
    assert history and history[-1]["changed"] == ["license_source", "license_type"]

    # 已写入的证据不能被空值悄悄擦掉
    from ttauto.media.registry import MediaRegistryError

    with pytest.raises(MediaRegistryError):
        reg.upgrade_license(rec.asset_id, fields={"license_type": ""})


# ---------------------------------------------------------------------------
# ② 19 列旧结构：结构兼容，但授权台账无处可存 → 必须失败关闭
# ---------------------------------------------------------------------------
def test_t02_legacy_19_columns_is_structurally_compatible_but_blocks(tmp_path):
    legacy = make_registry(tmp_path, license_columns=False, name="legacy.db")
    assert legacy.available_license_columns() == frozenset()

    # 结构兼容：19 列的基础字段照常读写
    rec, created = legacy.register(
        source_url="https://example.org/old.jpg", media_type="image",
        rights_status=RIGHTS_OWNED, download_status=DOWNLOADED,
        local_path=str(tmp_path / "old.jpg"), sha256="a" * 64,
        verification_status="VERIFIED", license_evidence="自有素材")
    assert created is True
    assert legacy.get(rec.asset_id).rights_status == RIGHTS_OWNED

    # 但授权台账写不进去 —— 拒绝静默丢弃
    from ttauto.media.registry import MediaRegistryError

    with pytest.raises(MediaRegistryError):
        legacy.register(source_url="https://example.org/old2.jpg",
                        media_type="image", license_type="cc_by")
    with pytest.raises(MediaRegistryError):
        legacy.upgrade_license(rec.asset_id, fields={"license_type": "cc_by"})

    # 判定层：缺列 → 阻断（结构不兼容 ≠ 授权有效）
    media = _Media(tmp_path, "legacy")
    loaded = legacy.get(rec.asset_id)
    verdict = structured_publish_candidate(
        loaded, columns=legacy.available_license_columns())
    assert_fail_closed(verdict, "IMG_LICENSE_COLUMNS_UNAVAILABLE")


# ---------------------------------------------------------------------------
# ③ 缺少授权台账（31 列但 12 列全 NULL）
# ---------------------------------------------------------------------------
def test_t03_missing_ledger_blocks(tmp_path):
    media = _Media(tmp_path)
    bare = SimpleNamespace(
        asset_id="bare", media_type="image", rights_status=RIGHTS_OWNED,
        verification_status="VERIFIED", download_status=DOWNLOADED,
        local_path=str(media.image), sha256=media.image_sha,
        license_evidence="自有素材", usage_restrictions="", source_url="https://x/y",
    )
    verdict = structured_publish_candidate(bare, columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_TYPE_MISSING", "IMG_LICENSE_SOURCE_MISSING")


# ---------------------------------------------------------------------------
# ④ 来源未批准
# ---------------------------------------------------------------------------
def test_t04_unapproved_license_source_blocks(tmp_path):
    media = _Media(tmp_path)
    for bad in ("none", "", "found_on_web"):
        verdict = structured_publish_candidate(
            _asset(media, license_source=bad), columns=set(LICENSE_COLUMNS))
        assert_fail_closed(verdict)


def test_t04b_unknown_source_value_is_named(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(
        _asset(media, license_source="found_on_web"), columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_SOURCE_NOT_APPROVED")


# ---------------------------------------------------------------------------
# ⑤ 单图授权未知
# ---------------------------------------------------------------------------
def test_t05_unknown_single_asset_blocks_whole_set(tmp_path):
    media = _Media(tmp_path)
    unknown = _asset(media, rights_status=RIGHTS_UNKNOWN)
    assert_fail_closed(
        structured_publish_candidate(unknown, columns=set(LICENSE_COLUMNS)),
        "IMG_BASE_NOT_CANDIDATE")

    # 一张好图 + 一张图授权未知 → 整组不得放行
    good = structured_publish_candidate(
        _asset(media, asset_id="good"), columns=set(LICENSE_COLUMNS))
    bad = structured_publish_candidate(unknown, columns=set(LICENSE_COLUMNS))
    assert good.ok is True and bad.ok is False
    assert (good.ok and bad.ok) is False


def test_t05b_license_type_unknown_blocks(tmp_path):
    media = _Media(tmp_path)
    for bad in (None, "", "unknown", "none"):
        assert_fail_closed(
            structured_publish_candidate(_asset(media, license_type=bad),
                                         columns=set(LICENSE_COLUMNS)))


# ---------------------------------------------------------------------------
# ⑥ 授权条款证据缺失 / 不可校验
# ---------------------------------------------------------------------------
def test_t06_evidence_missing_or_unverifiable_blocks(tmp_path):
    media = _Media(tmp_path)
    cols = set(LICENSE_COLUMNS)

    assert_fail_closed(
        structured_publish_candidate(_asset(media, license_document_path=""),
                                     columns=cols),
        "IMG_LICENSE_EVIDENCE_MISSING")
    assert_fail_closed(
        structured_publish_candidate(_asset(media, license_document_sha256=""),
                                     columns=cols),
        "IMG_LICENSE_EVIDENCE_UNHASHED")
    assert_fail_closed(
        structured_publish_candidate(
            _asset(media, license_document_path=str(tmp_path / "nope.pdf")),
            columns=cols),
        "IMG_LICENSE_EVIDENCE_UNREADABLE")


def test_t06b_self_owned_still_needs_attestation(tmp_path):
    media = _Media(tmp_path)
    owned = _asset(media, rights_status=RIGHTS_OWNED, license_type="statutory",
                   license_source="statutory", license_document_path="",
                   license_document_sha256="", license_evidence="")
    assert_fail_closed(
        structured_publish_candidate(owned, columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_EVIDENCE_MISSING")


# ---------------------------------------------------------------------------
# ⑦ 文件 SHA256 不一致
# ---------------------------------------------------------------------------
def test_t07_media_file_replaced_after_registration_blocks(tmp_path):
    media = _Media(tmp_path)
    registered = _asset(media)
    assert structured_publish_candidate(
        registered, columns=set(LICENSE_COLUMNS)).ok is True

    media.image.write_bytes(b"\xff\xd8\xff\xe0SWAPPED")     # 登记后被换掉
    assert_fail_closed(
        structured_publish_candidate(registered, columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_HASH_MISMATCH")


def test_t07b_missing_sha256_blocks(tmp_path):
    media = _Media(tmp_path)
    assert_fail_closed(
        structured_publish_candidate(_asset(media, sha256=""),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_HASH_UNAVAILABLE")


def test_t07c_license_document_replaced_blocks(tmp_path):
    media = _Media(tmp_path)
    registered = _asset(media)
    media.doc.write_bytes(b"TAMPERED-CONTRACT")
    assert_fail_closed(
        structured_publish_candidate(registered, columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_EVIDENCE_TAMPERED")


# ---------------------------------------------------------------------------
# ⑧ 非商业许可证
# ---------------------------------------------------------------------------
def test_t08_noncommercial_license_blocks(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(
        _asset(media, license_type="cc_by_nc"), columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_NONCOMMERCIAL_TYPE")


def test_t08b_editorial_only_uses_blocks_commercial(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(
        _asset(media, allowed_uses=json.dumps(["editorial", "adapt"])),
        columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_COMMERCIAL_NOT_ALLOWED")


# ---------------------------------------------------------------------------
# ⑨ 商业允许但禁止编辑
# ---------------------------------------------------------------------------
def test_t09_no_derivative_blocks_adaptation(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(
        _asset(media, allowed_uses=json.dumps(["editorial", "commercial"])),
        columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_ADAPTATION_NOT_ALLOWED")

    # 同一份素材，如果不做二次创作，改编这一项就不再是义务
    relaxed = structured_publish_candidate(
        _asset(media, allowed_uses=json.dumps(["editorial", "commercial"])),
        columns=set(LICENSE_COLUMNS), require_adaptation=False)
    assert relaxed.ok is True, relaxed.codes


# ---------------------------------------------------------------------------
# ⑩ 必须署名但未署
# ---------------------------------------------------------------------------
def test_t10_attribution_required_but_missing_blocks(tmp_path):
    media = _Media(tmp_path)
    assert_fail_closed(
        structured_publish_candidate(_asset(media, attribution_text=""),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_ATTRIBUTION_MISSING")


def test_t10b_attribution_unknown_blocks_and_zero_is_not_an_obligation(tmp_path):
    media = _Media(tmp_path)
    assert_fail_closed(
        structured_publish_candidate(_asset(media, attribution_required=None),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_ATTRIBUTION_UNKNOWN")
    # 明确写 0 → 不得凭空创造署名义务
    assert structured_publish_candidate(
        _asset(media, attribution_required=0, attribution_text=""),
        columns=set(LICENSE_COLUMNS)).ok is True


# ---------------------------------------------------------------------------
# ⑪ 地域限制不满足
# ---------------------------------------------------------------------------
def test_t11_territory_not_covering_actual_use_blocks(tmp_path):
    media = _Media(tmp_path)
    assert_fail_closed(
        structured_publish_candidate(_asset(media, license_territory="US"),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_TERRITORY_NOT_ALLOWED")
    assert_fail_closed(
        structured_publish_candidate(_asset(media, license_territory="某个看不懂的写法"),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_TERRITORY_NOT_ALLOWED")
    # 只有分隔符 = 有条款但读不出任何地域 → UNKNOWN（同样拒绝）
    assert_fail_closed(
        structured_publish_candidate(_asset(media, license_territory=" / "),
                                     columns=set(LICENSE_COLUMNS)),
        "IMG_LICENSE_TERRITORY_UNKNOWN")


def test_t11b_no_territory_clause_creates_no_extra_obligation(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(
        _asset(media, license_territory=""), columns=set(LICENSE_COLUMNS))
    assert verdict.ok is True, verdict.codes
    assert "IMG_LICENSE_TERRITORY_UNSPECIFIED" in verdict.warnings


# ---------------------------------------------------------------------------
# ⑫ 明确允许且证据完整 → 正例
# ---------------------------------------------------------------------------
def test_t12_fully_licensed_asset_passes(tmp_path):
    media = _Media(tmp_path)
    verdict = structured_publish_candidate(_asset(media), columns=set(LICENSE_COLUMNS))
    assert verdict.ok is True, verdict.codes
    assert verdict.codes == []

    # 无限期 + 明确不要求署名 也是一种合法正例
    perpetual = _asset(media, license_valid_until="perpetual",
                       attribution_required=0, attribution_text="")
    assert structured_publish_candidate(
        perpetual, columns=set(LICENSE_COLUMNS)).ok is True


# ---------------------------------------------------------------------------
# ⑬ media_required=false 时不得无故强制要求图片授权
# ---------------------------------------------------------------------------
class _FakeQueue:
    def __init__(self, task):
        self._task = task

    def get_task(self, task_id):
        return self._task if str(task_id) == self._task.task_id else None


class _FakeRegistry:
    def __init__(self, assets, columns=None):
        self._assets = list(assets)
        self._columns = columns

    def list_by_trend(self, trend_id):      # noqa: ARG002
        return list(self._assets)

    def available_license_columns(self):
        return (frozenset(LICENSE_COLUMNS) if self._columns is None
                else frozenset(self._columns))


def _task(content_type="article", trend_id="t-1", payload=None, title=""):
    return SimpleNamespace(
        task_id="t-1", status="READY", trend_id=trend_id,
        content_type=content_type, payload={"content": {"content_type": content_type}, **(payload or {})}, title=title,
        attempts=0, source_url="", created_at="", updated_at="")


def _gate_result(assets, *, task=None, columns=None, require_media_types=None):
    task = task or _task()
    gate = ReleaseGate(None, timezone="Asia/Shanghai", task_queue=_FakeQueue(task),
                       media_registry=_FakeRegistry(assets, columns),
                       require_media_types=require_media_types)
    return gate.check_by_task_id(task.task_id)


def _failed(result) -> set:
    return {c.name for c in result.checks if not c.ok}


def test_t13_media_not_required_does_not_force_license(tmp_path):
    media = _Media(tmp_path)
    bad = _asset(media, rights_status=RIGHTS_UNKNOWN)      # 授权完全不明

    # 体裁不要求素材 → 不因为图片授权去阻断（图片本身也不该被使用）
    optional = _gate_result([bad], task=_task(content_type="micro_post"))
    assert "media_license_structured" not in _failed(optional)
    # 逐素材的结构化结论仍然如实记录（拒绝照记，只是不参与本次终判）
    assert optional.assets[0]["license_ok"] is False

    # 同一份素材，一旦体裁要求素材 → 必须阻断
    required = _gate_result([bad], task=_task(content_type="article"))
    assert required.ok is False
    assert "media_license_structured" in _failed(required)
    assert required.assets[0]["license_ok"] is False


# ---------------------------------------------------------------------------
# ⑭ 旧 publish_candidate 契约回归（不得被本轮改动破坏）
# ---------------------------------------------------------------------------
def test_t14_legacy_publish_candidate_contract_unchanged(tmp_path):
    from ttauto.media.registry import MediaAssetRecord

    rec = MediaAssetRecord(
        asset_id="legacy-1", trend_id="t", source_url="https://x/y",
        media_type="image", download_status=DOWNLOADED, rights_status=RIGHTS_OWNED,
        local_path=str(tmp_path / "legacy.jpg"), sha256="d" * 64,
        verification_status="VERIFIED")
    # V1 契约：权益允许 + 文件在位 + 校验通过 → True（不看 license_evidence）
    assert rec.publish_candidate is True
    # 但结构化判定必须拒绝（这正是本轮要补的缺口）
    assert structured_publish_candidate(
        rec, columns=set(LICENSE_COLUMNS)).ok is False


# ---------------------------------------------------------------------------
# ⑮ ReleaseGate 确实调用 structured_publish_candidate
# ---------------------------------------------------------------------------
def test_t15_release_gate_calls_structured_publish_candidate(tmp_path, monkeypatch):
    media = _Media(tmp_path)
    calls = []
    real = rg.structured_publish_candidate

    def spy(asset, **kwargs):
        calls.append(asset)
        return real(asset, **kwargs)

    monkeypatch.setattr(rg, "structured_publish_candidate", spy)
    result = _gate_result([_asset(media)], task=_task(content_type="article"))
    assert len(calls) == 1, "闸门必须把每一份素材都送进结构化判定"
    # 结构化判定通过 → 这一项不应失败，且逐素材标志为 True
    assert "media_license_structured" not in _failed(result)
    assert result.assets[0]["license_ok"] is True


# ---------------------------------------------------------------------------
# ⑯ 旧接口不能覆盖新接口的 BLOCKING
# ---------------------------------------------------------------------------
def test_t16_legacy_true_cannot_override_structured_rejection(tmp_path):
    media = _Media(tmp_path)
    # publish_candidate 为 True（旧接口认为可以发），但台账不完整
    legacy_ok_but_no_ledger = _asset(
        media, rights_status=RIGHTS_OWNED, license_type=None, license_source=None,
        license_document_path="", license_document_sha256="",
        allowed_uses=None, license_valid_until=None, attribution_required=None,
        license_territory=None, portrait_rights_status=None)

    result = _gate_result([legacy_ok_but_no_ledger], task=_task(content_type="article"))
    assert result.ok is False, "旧 publish_candidate=True 不得让整条链放行"
    assert "media_license_structured" in _failed(result)
    assert result.assets[0]["license_ok"] is False
    detail = " ".join(result.reasons)
    assert "IMG_LICENSE" in detail, detail


def test_t16b_structured_rejects_even_when_legacy_says_yes(tmp_path):
    """旧属性为 True 时，结构化判定仍然必须否决。"""
    media = _Media(tmp_path)
    asset = _asset(media, license_type="cc_by_nc")       # 非商业许可
    assert asset.publish_candidate is True               # 旧接口：可以发

    result = _gate_result([asset], task=_task(content_type="article"))
    assert result.ok is False
    assert "media_license_structured" in _failed(result)
    assert result.assets[0]["license_ok"] is False
    assert "IMG_LICENSE_NONCOMMERCIAL_TYPE" in " ".join(result.reasons)


# ---------------------------------------------------------------------------
# ⑰ payload 空更新不能清除 media
# ---------------------------------------------------------------------------
def test_t17_blank_payload_updates_cannot_clear_media():
    assert "media" in PROTECTED_PAYLOAD_KEYS
    base = {"media": {"task_id": "t-1", "asset_ids": ["a1", "a2"],
                      "bound_at": "2026-01-01", "source": "manual"},
            "content": {"title": "x"}}

    for patch in ({"media": ""}, {"media": None}, {"media": {}},
                  {"media": {"asset_ids": []}}, {"media": {"asset_ids": "",
                                                           "task_id": None}}):
        out = merge_payload(base, patch)
        assert out["media"]["asset_ids"] == ["a1", "a2"], patch
        assert out["media"]["task_id"] == "t-1", patch


def test_t17b_other_payload_merge_semantics_intact():
    base = {"news": {"content": "正文", "content_sha256": _sha("正文".encode())},
            "generation": {"model": "m1"}, "x": 1}
    out = merge_payload(base, {"generation": {"note": "n"}, "x": 2})
    assert out["generation"] == {"model": "m1", "note": "n"}
    assert out["x"] == 2
    assert out["news"]["content"] == "正文"


# ---------------------------------------------------------------------------
# ⑱ 正常素材绑定可以保留 / 正常更新仍然生效
# ---------------------------------------------------------------------------
def test_t18_normal_binding_still_works():
    # V4.2-B2-1a-R：普通 payload 更新**不得**改变绑定身份（asset_ids / task_id）。
    base = {"media": {"task_id": "t-1", "asset_ids": ["a1"]}}
    with pytest.raises(PayloadMergeRefused):
        merge_payload(base, {"media": {"asset_ids": ["a1", "a2"],
                                       "note": "补一张图"}})
    # 非身份展示字段仍可更新，绑定身份不变
    out = merge_payload(base, {"media": {"note": "补一张图"}})
    assert out["media"]["asset_ids"] == ["a1"]
    assert out["media"]["note"] == "补一张图"
    assert out["media"]["task_id"] == "t-1"


def test_t18b_binding_survives_unrelated_updates():
    base = {"media": {"task_id": "t-1", "asset_ids": ["a1"]}}
    out = merge_payload(base, {"content": {"title": "改了标题"}})
    assert out["media"]["asset_ids"] == ["a1"]


# ---------------------------------------------------------------------------
# ⑲ 显式解绑：唯一合法路径，且自带审计
# ---------------------------------------------------------------------------
def test_t19_explicit_unbind_requires_reason_and_keeps_history(tmp_path):
    db = tmp_path / "q.db"
    db.write_bytes(b"")
    q = TaskQueue(str(db), timezone="Asia/Shanghai")
    q.init_db()
    try:
        task, _ = q.create_task(task_type="hotspot", dedup_key="k1", title="t",
                                payload={"media": {"task_id": "t-1",
                                                   "asset_ids": ["a1", "a2"]}})
        # 普通空更新无法解绑
        q.update_status(task.task_id, task.status, payload={"media": {}})
        still = q.get_task(task.task_id)
        assert (still.payload or {})["media"]["asset_ids"] == ["a1", "a2"]

        # 没有 reason 的显式解绑也必须拒绝
        with pytest.raises(TaskQueueError):
            q.unbind_media(task.task_id, reason="  ")

        after = q.unbind_media(task.task_id, reason="素材被判定侵权",
                               operator="ops-1")
        media = (after.payload or {})["media"]
        assert media["asset_ids"] == []
        assert media["unbind_reason"] == "素材被判定侵权"
        assert media["unbind_operator"] == "ops-1"
        assert media["unbind_history"][-1]["previous"]["asset_ids"] == ["a1", "a2"]
        # 解绑不改任务状态
        assert after.status == task.status
    finally:
        q.close()


# ---------------------------------------------------------------------------
# ⑳ 自由文本写得再漂亮，也不能替代结构化台账（本轮核心要求）
# ---------------------------------------------------------------------------
def test_t20_pretty_free_text_cannot_pass_the_gate(tmp_path):
    """19 列的 ``license_evidence`` / ``usage_restrictions`` 不是授权依据。

    这两段是**自由文本**，用正则去理解它等于在猜："有效期一年"抽不到日期、
    "仅限部分地区"抽不到地域 —— 猜不到的结论一律是"没有限制"。
    本用例锁死：文本再完美，只要没有 12 列台账，闸门必须拒绝。
    """
    media = _Media(tmp_path)
    silver_tongue = _asset(
        media,
        # 自由文本写得毫无破绽
        license_evidence="已取得书面授权，合同编号 CT-2026-001，永久有效，允许商用",
        usage_restrictions="可商用、可改编、全球范围、无需署名、永久有效",
        # 但 12 列台账一项都没填
        license_type=None, license_source=None, license_document_path="",
        license_document_sha256="", license_valid_from=None,
        license_valid_until=None, license_territory=None, allowed_uses=None,
        attribution_required=None, attribution_text=None,
        portrait_rights_status=None)

    verdict = structured_publish_candidate(silver_tongue,
                                           columns=set(LICENSE_COLUMNS))
    assert_fail_closed(verdict, "IMG_LICENSE_TYPE_MISSING")

    result = _gate_result([silver_tongue], task=_task(content_type="article"))
    assert result.ok is False
    assert result.assets[0]["license_ok"] is False


# ---------------------------------------------------------------------------
# ㉑ license_checker 结构化优先（审核阶段与闸门同判据）
# ---------------------------------------------------------------------------
def _ctx(asset, *, media_required=True):
    from content_quality.models import ReviewContext

    return ReviewContext(
        content_id="c-1", content_type="article", version=1,
        draft=SimpleNamespace(), assets=[asset], media_required=media_required,
        content_sha256="deadbeef")


def test_t21_license_checker_prefers_structured_fields(tmp_path):
    from content_quality import license_checker
    from content_quality.config import ReviewConfig

    media = _Media(tmp_path)
    # usage_restrictions 里写着"允许商用"（正则看不出禁令），
    # 但结构化 allowed_uses 只有 editorial → 结构优先，必须判为不可商用
    asset = _asset(media, allowed_uses=json.dumps(["editorial"]),
                   usage_restrictions="允许商用")
    verdict = license_checker.audit_asset(asset, ReviewConfig())
    assert verdict.structured is True
    assert verdict.commercial_ok is False
    assert "IMG_LICENSE_COMMERCIAL_NOT_ALLOWED" in verdict.structured_codes
    assert verdict.releases is False

    res = license_checker.check(_ctx(asset))
    from content_quality.models import CHECK_FAIL

    assert res.status == CHECK_FAIL
    codes = {c.code for c in res.findings}
    assert "IMG_LICENSE_COMMERCIAL_NOT_ALLOWED" in codes


def test_t21b_license_checker_structured_pass_keeps_status_pass(tmp_path):
    from content_quality import license_checker
    from content_quality.config import ReviewConfig
    from content_quality.models import CHECK_PASS

    media = _Media(tmp_path)
    asset = _asset(media)
    res = license_checker.check(_ctx(asset), config=ReviewConfig())
    assert res.status == CHECK_PASS, [c.code for c in res.findings]
    assert not any(c.code.startswith("IMG_LICENSE_") for c in res.findings
                   if c.severity == "BLOCKING")


def test_t21c_free_text_path_still_blocks_legacy_records(tmp_path):
    """没有台账的老记录走正则兜底，但兜底只用于**拒绝**，不用于放行。"""
    from content_quality import license_checker
    from content_quality.config import ReviewConfig
    from content_quality.models import CHECK_FAIL

    media = _Media(tmp_path)
    legacy = SimpleNamespace(
        asset_id="legacy-txt", media_type="image", rights_status=RIGHTS_LICENSED,
        verification_status="VERIFIED", download_status=DOWNLOADED,
        local_path=str(media.image), sha256=media.image_sha,
        license_evidence="合同 A-1", usage_restrictions="禁止商用",
        source_url="https://x/y", payload={})
    verdict = license_checker.audit_asset(legacy, ReviewConfig())
    assert verdict.structured is False
    assert verdict.commercial_ok is False
    res = license_checker.check(_ctx(legacy))
    assert res.status == CHECK_FAIL
    assert "LICENSE_NO_COMMERCIAL" in {c.code for c in res.findings}

