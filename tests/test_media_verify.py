"""素材文件检查测试（阶段 3 · 需求 6.2/6.4）。

覆盖：魔数嗅探、扩展名一致性、图片真实解码（Pillow）、视频在缺 FFmpeg 时
只做容器级检查并标 DEFERRED、损坏文件判 FAILED、哈希稳定性。
"""
from __future__ import annotations

from ttauto.media.verify import (
    AUDIO,
    DEFERRED,
    EXT_EXPECTED_KIND,
    FAILED,
    IMAGE,
    UNKNOWN_KIND,
    VERIFIED,
    VIDEO,
    compute_sha256,
    kind_from_extension,
    sniff,
    verify_bytes,
    verify_file,
)


# ------------------------------------------------------------------ 嗅探
def test_sniff_png(png_bytes):
    assert sniff(png_bytes) == ("image/png", IMAGE)


def test_sniff_jpeg(jpeg_bytes):
    assert sniff(jpeg_bytes) == ("image/jpeg", IMAGE)


def test_sniff_mp4(mp4_bytes):
    assert sniff(mp4_bytes) == ("video/mp4", VIDEO)


def test_sniff_too_short_is_unknown():
    assert sniff(b"abc") == ("", UNKNOWN_KIND)


def test_sniff_garbage_is_unknown():
    assert sniff(b"\x00\x01\x02\x03" * 10)[1] == UNKNOWN_KIND


def test_kind_from_extension():
    assert kind_from_extension("a.JPG") == IMAGE
    assert kind_from_extension("b.MP4") == VIDEO
    assert kind_from_extension("c.mp3") == AUDIO
    assert kind_from_extension("d.unknownext") == UNKNOWN_KIND
    assert EXT_EXPECTED_KIND


# ---------------------------------------------------------- 图片：通过
def test_verify_png_verified(png_bytes):
    res = verify_bytes(png_bytes, filename="pic.png")
    assert res.ok is True
    assert res.status == VERIFIED
    assert res.sniffed_kind == IMAGE
    assert res.sniffed_mime == "image/png"
    assert res.image_decoded is True
    assert len(res.sha256) == 64
    assert res.size_bytes == len(png_bytes)
    assert res.errors == []


def test_verify_jpeg_verified(jpeg_bytes):
    res = verify_bytes(jpeg_bytes, filename="photo.jpeg")
    assert res.status == VERIFIED
    assert res.image_decoded is True


# ---------------------------------------------------------- 图片：失败
def test_verify_empty_bytes_failed():
    res = verify_bytes(b"", filename="empty.png")
    assert res.ok is False
    assert res.status == FAILED
    assert any("空" in e for e in res.errors)


def test_verify_corrupted_png_failed(corrupted_png):
    res = verify_bytes(corrupted_png, filename="broken.png")
    assert res.ok is False
    assert res.status == FAILED
    assert res.image_decoded is False
    assert any("解码" in e for e in res.errors)


def test_verify_extension_mismatch_failed(png_bytes):
    # 真实是 PNG，但扩展名声明为 mp4 → 应判不一致
    res = verify_bytes(png_bytes, filename="disguised.mp4")
    assert res.ok is False
    assert res.status == FAILED
    assert any("不一致" in e for e in res.errors)


def test_verify_unknown_type_failed():
    res = verify_bytes(b"\x99\x88\x77" * 300, filename="mystery.bin")
    assert res.ok is False
    assert any("无法识别" in e for e in res.errors)


def test_verify_oversized_failed(png_bytes):
    res = verify_bytes(png_bytes, filename="big.png", max_size_mb=0)
    assert res.ok is False
    assert any("过大" in e for e in res.errors)


def test_verify_kind_not_allowed_failed(mp4_bytes):
    res = verify_bytes(mp4_bytes, filename="clip.mp4", allowed_kinds=(IMAGE,))
    assert res.ok is False
    assert any("不支持" in e for e in res.errors)


# ------------------------------------------------------ 视频：只做容器级
def test_verify_video_deferred_without_ffmpeg(mp4_bytes):
    res = verify_bytes(mp4_bytes, filename="clip.mp4")
    assert res.ok is True
    assert res.status == DEFERRED
    assert res.sniffed_kind == VIDEO
    assert res.deferred_checks            # 明确列出未完成的检查项
    assert any("FFmpeg" in n for n in res.notes)
    assert res.errors == []


# -------------------------------------------------------- 磁盘文件入口
def test_verify_file_missing(tmp_path):
    res = verify_file(tmp_path / "nope.png")
    assert res.ok is False
    assert any("不存在" in e for e in res.errors)


def test_verify_file_on_disk(tmp_path, png_bytes):
    p = tmp_path / "real.png"
    p.write_bytes(png_bytes)
    res = verify_file(p)
    assert res.status == VERIFIED
    assert res.sha256 == compute_sha256(png_bytes)


def test_compute_sha256_stable():
    assert compute_sha256(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert compute_sha256(b"abc") == compute_sha256(b"abc")
