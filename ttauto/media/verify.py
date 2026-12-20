"""素材文件检查：存在性、大小、扩展名与真实内容是否一致、图片可解码、哈希。

视频检查分两档，绝不混淆：
    * **有 FFmpeg**（PATH / 配置 ``media.ffmpeg_path`` / 常见安装目录）：
      用 ``ffprobe`` 真实解析时长、分辨率与音视频流，检查通过即 ``VERIFIED``。
    * **没有 FFmpeg**：只做容器级检查（魔数 / 大小 / 哈希），状态记 ``DEFERRED``
      并在 ``deferred_checks`` 里逐项写明「未完成的检查项」，不假装已校验。

依赖：Pillow（图片解码）、FFmpeg（视频，可选）。
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 检查状态
VERIFIED = "VERIFIED"
FAILED = "FAILED"
DEFERRED = "DEFERRED"

IMAGE = "image"
VIDEO = "video"
AUDIO = "audio"
UNKNOWN_KIND = "unknown"

#: (魔术字节前缀, mime, 素材类型)
MAGIC_SIGNATURES: List[Tuple[bytes, str, str]] = [
    (b"\xff\xd8\xff", "image/jpeg", IMAGE),
    (b"\x89PNG\r\n\x1a\n", "image/png", IMAGE),
    (b"GIF87a", "image/gif", IMAGE),
    (b"GIF89a", "image/gif", IMAGE),
    (b"BM", "image/bmp", IMAGE),
    (b"\x00\x00\x01\x00", "image/x-icon", IMAGE),
    (b"\x1a\x45\xdf\xa3", "video/webm", VIDEO),          # WebM / Matroska
    (b"RIFF", "video/avi", VIDEO),                        # 可能为 avi 或 webp，需二次判断
    (b"\x00\x00\x00\x18ftyp", "video/mp4", VIDEO),
    (b"\x00\x00\x00\x20ftyp", "video/mp4", VIDEO),
    (b"OggS", "audio/ogg", AUDIO),
    (b"ID3", "audio/mpeg", AUDIO),
]

EXT_EXPECTED_KIND: Dict[str, str] = {
    "jpg": IMAGE, "jpeg": IMAGE, "png": IMAGE, "webp": IMAGE,
    "gif": IMAGE, "bmp": IMAGE,
    "mp4": VIDEO, "mov": VIDEO, "webm": VIDEO, "mkv": VIDEO, "avi": VIDEO,
    "mp3": AUDIO, "m4a": AUDIO, "wav": AUDIO, "ogg": AUDIO,
}


@dataclass
class FileCheckResult:
    ok: bool
    status: str                       # VERIFIED | FAILED | DEFERRED
    sha256: str = ""
    size_bytes: int = 0
    declared_kind: str = ""
    sniffed_kind: str = UNKNOWN_KIND
    sniffed_mime: str = ""
    image_decoded: bool = False
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    deferred_checks: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "declared_kind": self.declared_kind,
            "sniffed_kind": self.sniffed_kind,
            "sniffed_mime": self.sniffed_mime,
            "image_decoded": self.image_decoded,
            "errors": list(self.errors),
            "notes": list(self.notes),
            "deferred_checks": list(self.deferred_checks),
        }


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sniff(data: bytes) -> Tuple[str, str]:
    """根据魔数推断 (mime, 素材类型)。"""
    if len(data) < 12:
        return ("", UNKNOWN_KIND)
    for sig, mime, kind in MAGIC_SIGNATURES:
        if data.startswith(sig):
            if sig == b"RIFF":
                brand = data[8:12]
                if brand == b"WEBP":
                    return ("image/webp", IMAGE)
                if brand == b"AVI ":
                    return ("video/avi", VIDEO)
                return ("application/riff", UNKNOWN_KIND)
            return (mime, kind)
    # ISO BMFF: 大小(4) + 'ftyp'
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"qt  ",):
            return ("video/quicktime", VIDEO)
        return ("video/mp4", VIDEO)
    return ("", UNKNOWN_KIND)


def kind_from_extension(filename: str) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    return EXT_EXPECTED_KIND.get(ext, UNKNOWN_KIND)


def verify_bytes(
    data: bytes,
    *,
    filename: str = "",
    declared_kind: str = "",
    max_size_mb: int = 50,
    allowed_kinds: Optional[Tuple[str, ...]] = None,
    ffmpeg_path: str = "",
    timezone: str = "Asia/Shanghai",
) -> FileCheckResult:
    """检查一段媒体字节。不写磁盘（视频探测会临时落盘，用完即删）。"""
    allowed_kinds = allowed_kinds or (IMAGE, VIDEO, AUDIO)
    res = FileCheckResult(ok=False, status=FAILED)
    res.size_bytes = len(data)
    res.declared_kind = declared_kind or kind_from_extension(filename)

    if not data:
        res.errors.append("文件内容为空（0 字节）")
        return res

    max_bytes = max_size_mb * 1024 * 1024
    if res.size_bytes > max_bytes:
        res.errors.append(f"文件过大：{res.size_bytes} 字节 > 上限 {max_size_mb} MB")

    if res.size_bytes < 512:
        res.notes.append(f"文件偏小（{res.size_bytes} 字节），可能是占位或截断文件")

    res.sha256 = compute_sha256(data)

    mime, sniffed = sniff(data)
    res.sniffed_mime = mime
    res.sniffed_kind = sniffed

    if sniffed == UNKNOWN_KIND:
        res.errors.append("无法识别的文件类型（魔数不匹配任何已知图片/视频格式）")
    elif res.declared_kind not in (UNKNOWN_KIND, "") and sniffed != res.declared_kind:
        res.errors.append(
            f"扩展名与实际内容不一致：扩展名推断为 {res.declared_kind}，实际为 {sniffed}"
        )
    elif sniffed not in allowed_kinds:
        res.errors.append(f"不支持的素材类型：{sniffed}")

    if sniffed == IMAGE and not res.errors:
        decoded, why = _try_decode_image(data)
        res.image_decoded = decoded
        if not decoded:
            res.errors.append(f"图片无法解码：{why}")

    if sniffed == VIDEO and not res.errors:
        _check_video(
            data, filename=filename, res=res,
            ffmpeg_path=ffmpeg_path, timezone=timezone,
        )

    if res.errors:
        res.ok = False
        res.status = FAILED
    elif res.deferred_checks:
        res.ok = True
        res.status = DEFERRED
    else:
        res.ok = True
        res.status = VERIFIED
    return res


def _check_video(
    data: bytes,
    *,
    filename: str,
    res: FileCheckResult,
    ffmpeg_path: str = "",
    timezone: str = "Asia/Shanghai",
) -> None:
    """视频检查：有 FFmpeg 就真解析时长/流，没有就明确记为 DEFERRED。"""
    from . import ffmpeg as ff

    cap = ff.detect(ffmpeg_path, timezone=timezone)
    if not cap.can_probe_video:
        res.deferred_checks.extend([
            "视频时长（需 FFmpeg/ffprobe）",
            "音视频同步（需 FFmpeg）",
            "转码与关键帧（需 FFmpeg）",
        ])
        res.notes.append("FFmpeg 不可用，视频仅完成容器级检查（魔数/大小/哈希）")
        return

    probe_res = _probe_temp_video(data, filename=filename, cap=cap)
    res.notes.append(f"FFmpeg {cap.version} 已用于视频解析（{cap.ffmpeg_path}）")
    if not probe_res.ok:
        res.errors.extend(f"视频解析未通过：{e}" for e in probe_res.errors)
        return

    res.notes.append(
        f"时长 {probe_res.duration_seconds:.2f}s，"
        f"{probe_res.width}x{probe_res.height}，"
        f"视频编码 {probe_res.video_codec or '未知'}，"
        f"音频 {'有' if probe_res.has_audio_stream else '无'}"
    )
    if probe_res.duration_seconds < 1.0:
        res.notes.append(
            f"时长偏短（{probe_res.duration_seconds:.2f}s），发布前需人工确认是否完整"
        )


def _probe_temp_video(data: bytes, *, filename: str, cap) -> "object":
    """把字节写到临时文件再交给 ffprobe，用完立即删除。"""
    import os
    import tempfile

    from . import ffmpeg as ff

    suffix = Path(filename).suffix if filename else ".mp4"
    fd, tmp = tempfile.mkstemp(prefix="ttauto_media_", suffix=suffix or ".mp4")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return ff.probe_video(tmp, ffmpeg_path=cap.ffmpeg_path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:  # pragma: no cover
            pass


def verify_file(
    path: str | Path,
    *,
    declared_kind: str = "",
    max_size_mb: int = 50,
    allowed_kinds: Optional[Tuple[str, ...]] = None,
    ffmpeg_path: str = "",
    timezone: str = "Asia/Shanghai",
) -> FileCheckResult:
    """检查磁盘上的素材文件。"""
    p = Path(path)
    if not p.is_file():
        res = FileCheckResult(ok=False, status=FAILED)
        res.errors.append(f"文件不存在：{p}")
        return res
    try:
        data = p.read_bytes()
    except OSError as exc:
        res = FileCheckResult(ok=False, status=FAILED)
        res.errors.append(f"文件读取失败：{exc}")
        return res
    return verify_bytes(
        data, filename=p.name, declared_kind=declared_kind,
        max_size_mb=max_size_mb, allowed_kinds=allowed_kinds,
        ffmpeg_path=ffmpeg_path, timezone=timezone,
    )


def _try_decode_image(data: bytes) -> Tuple[bool, str]:
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - 本机已装 Pillow
        return (False, "未安装 Pillow，无法校验图片")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            return (True, f"{img.format} {img.size[0]}x{img.size[1]}")
    except Exception as exc:
        return (False, f"{type(exc).__name__}: {exc}")


__all__ = [
    "FileCheckResult", "verify_bytes", "verify_file", "sniff",
    "compute_sha256", "kind_from_extension",
    "VERIFIED", "FAILED", "DEFERRED", "IMAGE", "VIDEO", "AUDIO", "UNKNOWN_KIND",
    "EXT_EXPECTED_KIND", "MAGIC_SIGNATURES",
]
