"""素材登记表测试（阶段 3 · 需求 6.5/6.11）。

覆盖：登记幂等、按 sha256 去重、按 (来源, 热点, 类型) 去重、
权益状态属性、发布候选判定、查询与统计、重开数据库后数据仍在。
"""
from __future__ import annotations

import pytest

from ttauto.media import MediaRegistry
from ttauto.media.registry import (
    ALL_RIGHTS,
    DOWNLOADED,
    FAILED,
    LINK_ONLY,
    RIGHTS_ALLOWED,
    RIGHTS_CC0,
    RIGHTS_LICENSED,
    RIGHTS_OWNED,
    RIGHTS_PUBLIC_DOMAIN,
    RIGHTS_UNKNOWN,
    SKIPPED_NO_RIGHTS,
    MediaAssetRecord,
    MediaRegistryError,
)


def _reg(reg, **kw):
    base = dict(
        source_url="https://cdn.example.com/a.jpg",
        media_type="image",
        trend_id="t-1",
    )
    base.update(kw)
    return reg.register(**base)


# ------------------------------------------------------------- 基本登记
def test_register_creates_record(media_registry):
    rec, created = _reg(media_registry)
    assert created is True
    assert isinstance(rec, MediaAssetRecord)
    assert rec.asset_id
    assert rec.created_at and rec.updated_at
    assert rec.rights_status == RIGHTS_UNKNOWN


def test_register_idempotent_by_source(media_registry):
    rec1, c1 = _reg(media_registry, source_url="https://c/x.jpg")
    rec2, c2 = _reg(media_registry, source_url="https://c/x.jpg")
    assert (c1, c2) == (True, False)
    assert rec1.asset_id == rec2.asset_id
    assert media_registry.stats()["total"] == 1


def test_register_dedup_by_sha256(media_registry):
    sha = "a" * 64
    rec1, c1 = _reg(media_registry, source_url="https://c/1.jpg", sha256=sha)
    # 不同来源、不同热点，但同一文件内容 → 视为同一素材
    rec2, c2 = _reg(media_registry, source_url="https://c/2.jpg", trend_id="t-9", sha256=sha)
    assert (c1, c2) == (True, False)
    assert rec1.asset_id == rec2.asset_id
    assert media_registry.stats()["total"] == 1


def test_register_requires_source_url(media_registry):
    with pytest.raises(MediaRegistryError):
        media_registry.register(source_url="", media_type="image")


def test_register_requires_media_type(media_registry):
    with pytest.raises(MediaRegistryError):
        media_registry.register(source_url="https://c/a.jpg", media_type="")


# --------------------------------------------------------- 权益与候选
def test_rights_allowed_property(media_registry):
    owned, _ = _reg(media_registry, source_url="https://c/owned.jpg", rights_status=RIGHTS_OWNED)
    lic, _ = _reg(media_registry, source_url="https://c/lic.jpg", rights_status=RIGHTS_LICENSED)
    pd, _ = _reg(media_registry, source_url="https://c/pd.jpg", rights_status=RIGHTS_PUBLIC_DOMAIN)
    cc0, _ = _reg(media_registry, source_url="https://c/cc0.jpg", rights_status=RIGHTS_CC0)
    unk, _ = _reg(media_registry, source_url="https://c/unk.jpg", rights_status=RIGHTS_UNKNOWN)

    assert all(r.rights_allowed for r in (owned, lic, pd, cc0))
    assert unk.rights_allowed is False
    assert RIGHTS_ALLOWED == {RIGHTS_OWNED, RIGHTS_LICENSED, RIGHTS_PUBLIC_DOMAIN, RIGHTS_CC0}
    assert RIGHTS_UNKNOWN in ALL_RIGHTS


def test_publish_candidate_requires_rights_file_and_verification(media_registry):
    # 授权不明 → 即便文件齐备也不能发
    no_rights, _ = _reg(media_registry, source_url="https://c/1.jpg", rights_status=RIGHTS_UNKNOWN,
                        local_path="p/x.jpg", sha256="b" * 64,
                        download_status=DOWNLOADED, verification_status="VERIFIED")
    assert no_rights.publish_candidate is False

    # 授权通过但只有链接、没有文件 → 不能发
    link_only, _ = _reg(media_registry, source_url="https://c/2.jpg", rights_status=RIGHTS_OWNED,
                        download_status=LINK_ONLY)
    assert link_only.publish_candidate is False
    assert link_only.file_present is False

    # 校验失败 → 不能发
    failed, _ = _reg(media_registry, source_url="https://c/3.jpg", rights_status=RIGHTS_OWNED,
                     local_path="p/3.jpg", sha256="c" * 64,
                     download_status=DOWNLOADED, verification_status=FAILED)
    assert failed.publish_candidate is False

    # 三项齐备 → 可发
    ok, _ = _reg(media_registry, source_url="https://c/4.jpg", rights_status=RIGHTS_OWNED,
                 local_path="p/4.jpg", sha256="d" * 64,
                 download_status=DOWNLOADED, verification_status="VERIFIED")
    assert ok.publish_candidate is True
    assert ok.file_present is True


def test_record_to_dict_contains_flags(media_registry):
    rec, _ = _reg(media_registry)
    d = rec.to_dict()
    for key in ("asset_id", "rights_allowed", "file_present", "publish_candidate", "payload"):
        assert key in d


# ---------------------------------------------------------------- 查询
def test_get_and_lists(media_registry):
    _reg(media_registry, source_url="https://c/a.jpg", trend_id="t-1", media_type="image")
    _reg(media_registry, source_url="https://c/b.mp4", trend_id="t-1", media_type="video")
    _reg(media_registry, source_url="https://c/c.jpg", trend_id="t-2", media_type="image",
         rights_status=RIGHTS_OWNED)

    assert media_registry.get("does-not-exist") is None
    assert len(media_registry.list_by_trend("t-1")) == 2
    assert len(media_registry.list_by_trend("t-2")) == 1
    assert len(media_registry.list_by_trend("nope")) == 0

    assert len(media_registry.list_all(media_type="image")) == 2
    assert len(media_registry.list_all(media_type="video")) == 1
    assert len(media_registry.list_all(rights_status=RIGHTS_OWNED)) == 1


def test_stats_counts(media_registry):
    _reg(media_registry, source_url="https://c/a.jpg", rights_status=RIGHTS_UNKNOWN)
    _reg(media_registry, source_url="https://c/b.jpg", rights_status=RIGHTS_OWNED,
         local_path="p/b.jpg", sha256="e" * 64, download_status=DOWNLOADED,
         verification_status="VERIFIED")
    stats = media_registry.stats()
    assert stats["total"] == 2
    assert stats["by_rights_status"][RIGHTS_UNKNOWN] == 1
    assert stats["by_rights_status"][RIGHTS_OWNED] == 1
    assert stats["by_media_type"]["image"] == 2
    assert stats["publish_candidates"] == 1   # 只有 owned + 文件 + 校验通过那条


# ------------------------------------------------------------ 持久化
def test_persistence_across_reopen(tmp_path):
    db = tmp_path / "media.db"
    r1 = MediaRegistry(db, timezone="Asia/Shanghai")
    r1.init_db()
    rec, _ = r1.register(source_url="https://c/keep.jpg", media_type="image", trend_id="t-k",
                         rights_status=RIGHTS_OWNED)
    asset_id = rec.asset_id
    r1.close()

    r2 = MediaRegistry(db, timezone="Asia/Shanghai")
    r2.init_db()
    again = r2.get(asset_id)
    assert again is not None
    assert again.trend_id == "t-k"
    assert again.rights_status == RIGHTS_OWNED
    assert len(r2.list_by_trend("t-k")) == 1
    r2.close()


def test_init_db_is_idempotent(media_registry):
    media_registry.init_db()
    media_registry.init_db()
    assert media_registry.stats()["total"] == 0


# 让 SKIPPED_NO_RIGHTS 常量被引用（避免未使用告警）
def test_skipped_no_rights_constant():
    assert SKIPPED_NO_RIGHTS == "SKIPPED_NO_RIGHTS"
