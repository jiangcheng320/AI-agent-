#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §六：素材授权与文件哈希绑定的回归测试。

被测的核心命题只有一句：**授权是对"那一份文件"的授权，不是对"某个 asset_id"的授权。**

所以下面每一对测试都是"同一 asset_id，文件变了，授权还成不成立"：
    * 绑定一致        → ``BOUND_OK``
    * 文件被换掉      → ``HASH_MISMATCH``（阻断）
    * 有记录没哈希    → ``UNBOUND_RECORD``（不得据此升为已授权）
    * 文件不可读      → ``HASH_UNAVAILABLE``
    * 没有记录        → ``NO_RECORD``

另有四条铁律各一组：
    CDN 可访问 ≠ 获得授权 / EXIF 无版权 ≠ 无权利人 /
    无授权文件不许变 VERIFIED / 授权记录必须可追溯

最后一条特别重要：``verify_binding`` 是**只读**的，它没有任何写状态的入口。
测试里显式断言"调用前后素材对象一个字段都没变"，防止将来有人偷偷加"自动修复"。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import license_binding as lb  # noqa: E402
from content_quality import license_checker  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402


class Asset:
    """素材替身（字段与 MediaAssetRecord 对齐）。"""

    def __init__(self, path: Path, **over):
        self.asset_id = over.pop("asset_id", "a" * 32)
        self.trend_id = "7695000467810746422"
        self.source_url = over.pop("source_url", "https://example.org/p.jpg")
        self.local_path = str(path)
        self.media_type = over.pop("media_type", "image")
        self.download_status = over.pop("download_status", "DONE")
        self.rights_status = over.pop("rights_status", "owned")
        self.verification_status = over.pop("verification_status", "VERIFIED")
        self.sha256 = over.pop("sha256", "")
        self.license_evidence = over.pop("license_evidence", "自有素材")
        self.usage_restrictions = over.pop("usage_restrictions", "")
        self.payload = over.pop("payload", {})


def record_for(asset: Asset, sha: str = "", *, traceable: bool = True) -> dict:
    return {
        "asset_id": asset.asset_id,
        "sha256": sha,
        "rights_status": asset.rights_status,
        "license_evidence": asset.license_evidence,
        "evidence_ref": "合同编号 HT-2026-0912" if traceable else "",
        "authorized_at": "2026-09-12" if traceable else "",
        "authorizer": "内容运营组",
        "notes": "",
    }


def base_ctx(assets, **kw) -> ReviewContext:
    draft = ContentDraft(content_type="article", title="测试标题八个字",
                         body="正文" * 200, summary="摘要", tags=["体育"],
                         generated_by="llm:test")
    return ReviewContext(
        content_id="c-lb", content_type="article", version=1, draft=draft,
        topic={"title": "测试标题八个字", "source_url": "https://example.org/a",
               "collected_at": "2026-11-01T10:00:00+08:00"},
        assets=list(assets), media_required=True, media_ready=True,
        requires_image=True, extra={"ai_label_applied": True}, **kw)


# --------------------------------------------------------------- 五种绑定状态
def test_bound_ok_when_hash_matches(tmp_path):
    f = tmp_path / "p.jpg"
    f.write_bytes(b"original-bytes")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    v = lb.verify_binding(a)
    assert v.state == lb.BOUND_OK and v.trusted is True
    assert v.file_sha256 == v.record_sha256


def test_hash_mismatch_when_file_replaced(tmp_path):
    """授权后把文件换掉——这是本模块存在的全部理由。"""
    f = tmp_path / "p.jpg"
    f.write_bytes(b"original-bytes")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    # 换文件（内容不同、大小甚至可能相同）
    f.write_bytes(b"replaced-bytes")
    v = lb.verify_binding(a)
    assert v.state == lb.HASH_MISMATCH
    assert v.trusted is False
    assert v.file_sha256 != v.record_sha256


def test_unbound_record_is_not_trusted(tmp_path):
    """有授权记录但没记哈希 → 不能认为"当前文件已授权"。"""
    f = tmp_path / "p.jpg"
    f.write_bytes(b"whatever")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, "")}
    v = lb.verify_binding(a)
    assert v.state == lb.UNBOUND_RECORD and v.trusted is False


def test_hash_unavailable_when_file_missing(tmp_path):
    a = Asset(tmp_path / "nope.jpg")
    a.payload = {"authorization": record_for(a, "f" * 64)}
    v = lb.verify_binding(a)
    assert v.state == lb.HASH_UNAVAILABLE and v.trusted is False


def test_no_record_when_payload_empty(tmp_path):
    f = tmp_path / "p.jpg"
    f.write_bytes(b"x")
    a = Asset(f)                      # payload 为空
    v = lb.verify_binding(a)
    assert v.state == lb.NO_RECORD and v.record is None


# --------------------------------------------------------------- 四条铁律
def test_accessible_file_does_not_imply_authorization(tmp_path):
    """CDN 可访问（文件在、能哈希）≠ 获得授权。

    文件可读、哈希也对得上，但 ``rights_status=unknown`` 时授权检查必须仍判 FAIL。
    """
    f = tmp_path / "p.jpg"
    f.write_bytes(b"downloadable")
    a = Asset(f, rights_status="unknown", verification_status="",
              license_evidence="")
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    assert lb.verify_binding(a).state == lb.BOUND_OK      # 绑定没问题
    out = license_checker.check(base_ctx([a]))
    codes = {x.code for x in out.findings}
    assert out.status == "FAIL"
    assert "LICENSE_RIGHTS_UNKNOWN" in codes              # 授权仍然不通过


def test_missing_exif_does_not_mean_no_rights_holder(tmp_path):
    """文件里没有任何版权元数据，不影响判定——本模块从不从元数据推断权益。

    这里用"一个没有 EXIF 的裸文件 + 显式授权记录"来证明：
    结论完全由**显式记录**决定，与文件里有没有版权信息无关。
    """
    f = tmp_path / "bare.jpg"
    f.write_bytes(b"\xff\xd8\xff\xe0 no-exif-here \xff\xd9")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    v = lb.verify_binding(a)
    assert v.state == lb.BOUND_OK
    # 反过来：没有记录时，无论文件里有什么，都不能算已授权
    b = Asset(f)
    assert lb.verify_binding(b).state == lb.NO_RECORD


def test_binding_never_mutates_asset(tmp_path):
    """只读校验：调用前后素材字段必须完全一致（不存在"自动修复状态"的后门）。"""
    f = tmp_path / "p.jpg"
    f.write_bytes(b"abc")
    a = Asset(f, rights_status="unknown", verification_status="")
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    before = (a.asset_id, a.rights_status, a.verification_status,
              a.license_evidence, dict(a.payload))
    lb.verify_binding(a)
    after = (a.asset_id, a.rights_status, a.verification_status,
             a.license_evidence, dict(a.payload))
    assert before == after


def test_untraceable_record_is_flagged(tmp_path):
    f = tmp_path / "p.jpg"
    f.write_bytes(b"abc")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f),
                                             traceable=False)}
    v = lb.verify_binding(a)
    assert v.state == lb.BOUND_OK              # 绑定一致
    assert v.record.traceable is False         # 但记录不可追溯
    assert any("可追溯" in r for r in v.reasons)


# --------------------------------------------------------------- 与授权检查器集成
def test_license_checker_blocks_hash_mismatch(tmp_path):
    f = tmp_path / "p.jpg"
    f.write_bytes(b"original")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    f.write_bytes(b"swapped-after-authorization")
    out = license_checker.check(base_ctx([a]))
    codes = {x.code for x in out.findings}
    assert "LICENSE_HASH_MISMATCH" in codes
    assert out.status == "FAIL"
    blocking = [x for x in out.findings if x.code == "LICENSE_HASH_MISMATCH"]
    assert blocking[0].blocks_release is True


def test_license_checker_reports_no_ledger_as_minor(tmp_path):
    """没有授权台账是治理缺口，记 minor，不额外制造误拦。"""
    f = tmp_path / "p.jpg"
    f.write_bytes(b"abc")
    a = Asset(f)                    # 权益 owned + VERIFIED + 有 license_evidence
    out = license_checker.check(base_ctx([a]))
    codes = {x.code for x in out.findings}
    assert "LICENSE_AUTH_NO_LEDGER" in codes
    sev = {x.code: x.severity for x in out.findings}
    assert sev["LICENSE_AUTH_NO_LEDGER"] == "minor"
    assert out.status != "FAIL"      # 不得因此直接否决


def test_binding_states_are_reported(tmp_path):
    f = tmp_path / "p.jpg"
    f.write_bytes(b"abc")
    a = Asset(f)
    a.payload = {"authorization": record_for(a, lb.compute_sha256(f))}
    out = license_checker.check(base_ctx([a]))
    states = out.data["binding_states"]
    assert states[lb.BOUND_OK] == 1
    assert out.data["authorization_bindings"][0]["trusted"] is True
