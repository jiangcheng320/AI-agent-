"""素材服务测试（阶段 3 · 需求 6.5/6.6：授权闸门 + 文件归档）。

核心纪律验证：
    * 授权不明（含默认 unknown）→ 即使提供了文件也**不保存**，只登记链接；
    * 授权通过 + 文件合法 → 归档、校验、进入发布候选；
    * 视频缺 FFmpeg → 校验状态 DEFERRED（不假装完成），仍可作候选；
    * 文件损坏 → FAILED，不进候选，并记录失败原因。
"""
from __future__ import annotations

from ttauto.media import MediaService
from ttauto.media.registry import (
    DOWNLOADED,
    FAILED,
    LINK_ONLY,
    NOT_ATTEMPTED,
    RIGHTS_OWNED,
    RIGHTS_UNKNOWN,
    SKIPPED_NO_RIGHTS,
)


def _no_files(root):
    return [p for p in root.rglob("*") if p.is_file()]


# ---------------------------------------------------------- 授权闸门
def test_unknown_rights_does_not_save_file(media_service, png_bytes, tmp_path):
    res = media_service.import_asset(
        source_url="https://cdn.example.com/a.jpg",
        media_type="image",
        trend_id="t-1",
        data=png_bytes,
        filename="a.png",
        rights_status=RIGHTS_UNKNOWN,
    )
    assert res.saved_file is False
    assert res.record.local_path is None
    assert res.record.download_status == SKIPPED_NO_RIGHTS
    assert res.record.rights_allowed is False
    assert res.record.publish_candidate is False
    assert _no_files(media_service.media_dir) == []   # 磁盘上一个字节都不该有


def test_link_only_when_no_file_but_rights_ok(media_service):
    res = media_service.import_asset(
        source_url="https://cdn.example.com/a.jpg",
        media_type="image",
        trend_id="t-2",
        rights_status=RIGHTS_OWNED,
    )
    assert res.saved_file is False
    assert res.record.download_status == NOT_ATTEMPTED
    assert res.record.publish_candidate is False


def test_platform_media_is_link_only_and_unknown(media_service):
    res = media_service.register_platform_media(
        source_url="https://p3-sign.toutiaoimg.com/x.jpeg",
        media_type="image",
        trend_id="t-3",
        source_platform="toutiao_hot_board",
    )
    assert res.saved_file is False
    assert res.record.rights_status == RIGHTS_UNKNOWN
    assert res.record.local_path is None
    assert res.record.download_status == SKIPPED_NO_RIGHTS
    assert "转载" in res.record.usage_restrictions
    assert _no_files(media_service.media_dir) == []


def test_missing_local_file_falls_back_to_link_only(media_service, tmp_path):
    res = media_service.import_asset(
        source_url="https://cdn.example.com/a.jpg",
        media_type="image",
        trend_id="t-4",
        rights_status=RIGHTS_OWNED,
        local_file=tmp_path / "does-not-exist.png",
    )
    assert res.saved_file is False
    assert res.record.local_path is None
    assert "不存在" in res.record.failure_reason


# ---------------------------------------------------- 授权通过 → 归档
def test_owned_image_is_saved_and_candidate(media_service, png_bytes):
    res = media_service.import_asset(
        source_url="https://self.example.com/mine.png",
        media_type="image",
        trend_id="t-5",
        rights_status=RIGHTS_OWNED,
        license_evidence="自有拍摄素材",
        data=png_bytes,
        filename="mine.png",
    )
    assert res.saved_file is True
    assert res.record.download_status == DOWNLOADED
    assert res.record.verification_status == "VERIFIED"
    assert res.record.rights_allowed is True
    assert res.record.publish_candidate is True

    from pathlib import Path

    p = Path(res.record.local_path)
    assert p.is_file()
    assert p.read_bytes() == png_bytes
    # 路径按 sha256 前两位分桶，便于后续扩展
    assert res.record.sha256[:2] in p.as_posix()


def test_owned_video_deferred_but_candidate(media_service, mp4_bytes):
    res = media_service.import_asset(
        source_url="https://self.example.com/clip.mp4",
        media_type="video",
        trend_id="t-6",
        rights_status=RIGHTS_OWNED,
        license_evidence="自有拍摄素材",
        data=mp4_bytes,
        filename="clip.mp4",
    )
    assert res.saved_file is True
    assert res.record.verification_status == "DEFERRED"
    assert "FFmpeg" in res.record.verification_notes
    # 容器级检查通过 → 仍可作候选（真正的转码/时长检查留待装 FFmpeg）
    assert res.record.publish_candidate is True


def test_corrupted_file_failed_and_not_candidate(media_service, corrupted_png):
    res = media_service.import_asset(
        source_url="https://self.example.com/bad.png",
        media_type="image",
        trend_id="t-7",
        rights_status=RIGHTS_OWNED,
        data=corrupted_png,
        filename="bad.png",
    )
    assert res.saved_file is False
    assert res.record.download_status == FAILED
    assert res.record.verification_status == FAILED
    assert res.record.publish_candidate is False
    assert "校验失败" in res.record.failure_reason
    assert _no_files(media_service.media_dir) == []


def test_import_local_file_from_disk(media_service, tmp_path, png_bytes):
    src = tmp_path / "src.png"
    src.write_bytes(png_bytes)
    res = media_service.import_asset(
        source_url="https://self.example.com/src.png",
        media_type="image",
        trend_id="t-8",
        rights_status=RIGHTS_OWNED,
        local_file=src,
    )
    assert res.saved_file is True
    assert res.record.publish_candidate is True


def test_dedup_same_file_twice(media_service, png_bytes):
    a = media_service.import_asset(
        source_url="https://self.example.com/x1.png", media_type="image", trend_id="t-9",
        rights_status=RIGHTS_OWNED, data=png_bytes, filename="x.png",
    )
    b = media_service.import_asset(
        source_url="https://self.example.com/x2.png", media_type="image", trend_id="t-10",
        rights_status=RIGHTS_OWNED, data=png_bytes, filename="x.png",
    )
    assert a.created is True
    assert b.created is False
    assert a.record.asset_id == b.record.asset_id


# ------------------------------------------------------------ readiness
def test_readiness_partitions_assets(media_service, png_bytes):
    media_service.import_asset(
        source_url="https://self.example.com/ok.png", media_type="image", trend_id="t-r",
        rights_status=RIGHTS_OWNED, data=png_bytes, filename="ok.png",
    )
    media_service.import_asset(
        source_url="https://cdn.example.com/unknown.jpg", media_type="image", trend_id="t-r",
        rights_status=RIGHTS_UNKNOWN,
    )
    readiness = media_service.readiness("t-r")
    assert readiness.has_candidate is True
    assert len(readiness.candidates) == 1
    assert len(readiness.blocked) == 1          # unknown 那条被拦截
    assert len(readiness.link_only) == 1

    d = readiness.to_dict()
    assert d["candidate_count"] == 1
    assert d["blocked_count"] == 1
    assert d["has_candidate"] is True


def test_readiness_empty(media_service):
    readiness = media_service.readiness("nope")
    assert readiness.has_candidate is False
    assert readiness.assets == []


def test_requires_media_configuration(media_service):
    assert media_service.requires_media("article") is True
    assert media_service.requires_media("video") is True
    assert media_service.requires_media("micro_post") is False
    assert media_service.allowed_kinds("image") == ("image",)


def test_custom_service_require_media_for(media_registry, tmp_path):
    svc = MediaService(media_registry, media_dir=tmp_path / "m2",
                       require_media_for=["article"])
    assert svc.requires_media("article") is True
    assert svc.requires_media("video") is False
