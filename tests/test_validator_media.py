"""校验与素材授权测试（素材授权不明必须被拦截）。"""
from __future__ import annotations

import pytest

from ttauto.media import (
    DownloadDisabledError,
    MediaArchiver,
    MediaAsset,
    MediaError,
    compute_sha256,
    is_publish_allowed,
)
from ttauto.queue import Task
from ttauto.validator import (
    check_duplicate,
    check_media_authorization,
    check_text_quality,
    validate_publish_ready,
)


# ------------------------------------------------------------------ 素材
def test_unknown_license_not_publishable():
    assert is_publish_allowed("unknown") is False
    assert is_publish_allowed("") is False
    assert is_publish_allowed("owned") is True
    assert is_publish_allowed("cc0") is True


def test_media_authorization_blocks_unknown_source():
    assets = [
        MediaAsset(kind="image", source_url="https://p5-ex-gddgtc-sign.douyinpic.com/a.jpeg",
                   license_status="unknown"),
    ]
    res = check_media_authorization(assets)
    assert res.ok is False
    assert res.errors[0].code == "MEDIA_LICENSE_UNKNOWN"


def test_media_authorization_allows_licensed():
    assets = [MediaAsset(kind="image", source_url="https://mine.example/a.jpg",
                         license_status="owned")]
    res = check_media_authorization(assets)
    assert res.ok is True


def test_media_authorization_accepts_dict_payload():
    res = check_media_authorization([{"source_url": "u", "license_status": "unknown",
                                      "publish_allowed": False}])
    assert res.ok is False


def test_archiver_refuses_when_download_disabled(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=False)
    with pytest.raises(DownloadDisabledError):
        archiver.archive_bytes(b"data", kind="image", source_url="u", filename="a.jpg")


def test_archiver_rejects_empty_content(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=True)
    with pytest.raises(MediaError):
        archiver.archive_bytes(b"", kind="image", source_url="u", filename="a.jpg")


def test_archiver_writes_file_with_hash(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=True)
    data = b"fake-jpeg-bytes"
    asset = archiver.archive_bytes(data, kind="image", source_url="https://x/a.jpg",
                                   filename="a.jpg", content_type="image/jpeg")
    assert asset.sha256 == compute_sha256(data)
    assert asset.size_bytes == len(data)
    from pathlib import Path

    assert Path(asset.path).is_file()
    assert asset.license_status == "unknown"     # 默认授权状态
    assert asset.publish_allowed is False


# ------------------------------------------------------------------ 文案
def test_placeholder_content_rejected():
    res = check_text_quality("正常标题", "这里是模板占位内容，需替换")
    assert res.ok is False
    assert any(i.code == "PLACEHOLDER_CONTENT" for i in res.errors)


def test_empty_title_and_body_rejected():
    res = check_text_quality("", "")
    codes = {i.code for i in res.errors}
    assert "TITLE_EMPTY" in codes
    assert "BODY_EMPTY" in codes


def test_good_content_passes():
    res = check_text_quality("王曼昱横扫佐藤瞳夺冠", "在刚刚结束的比赛中，王曼昱以绝对优势夺冠。")
    assert res.ok is True


# ------------------------------------------------------------------ 去重
def test_duplicate_detection(queue):
    queue.create_task(task_type="hotspot", dedup_key="dup-k", title="重复热点")
    res = check_duplicate(queue, "dup-k")
    assert res.ok is False
    assert res.errors[0].code == "DUPLICATE_TASK"
    # 排除自身后不算重复
    task = queue.get_by_dedup_key("dup-k")
    assert check_duplicate(queue, "dup-k", exclude_task_id=task.task_id).ok is True


# ------------------------------------------------------------------ 发布闸门
def test_validate_publish_ready_blocks_unknown_media_and_placeholder(queue):
    task = Task(task_id="t1", task_type="hotspot", dedup_key="gate-1", title="闸门热点",
                status="READY", payload={"content": {"title": "闸门热点", "body": "模板占位内容"}})
    queue.create_task(task_type="hotspot", dedup_key="gate-1", title="闸门热点")
    media = [MediaAsset(kind="image", source_url="u", license_status="unknown")]
    res = validate_publish_ready(queue, task, media_assets=media)
    codes = {i.code for i in res.errors}
    assert "PLACEHOLDER_CONTENT" in codes
    assert "MEDIA_LICENSE_UNKNOWN" in codes
    assert res.ok is False
