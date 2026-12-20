"""素材模块。

两条并存的使用方式：

1. **持久化登记表（阶段 3 主路径）** —— :class:`MediaRegistry` +
   :class:`MediaService`：把素材登记进 SQLite，记录来源、授权状态、
   授权证据、使用限制、哈希、下载状态与失败原因，并执行权益闸门。
2. **轻量内存对象（阶段 2 遗留，测试仍在用）** —— :class:`MediaAsset` +
   :class:`MediaArchiver`：不做持久化，只做字节归档与授权白名单判断。

授权策略（强制，见 DECISIONS.md D-005）：
    只有 :data:`RIGHTS_ALLOWED` / :data:`PUBLISH_ALLOWED_LICENSES` 中的状态才允许
    进入发布候选；默认 ``unknown`` 一律只登记来源，不保存文件、不进入候选。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from ..paths import ensure_dir
from .registry import (
    ALL_RIGHTS,
    DOWNLOADED,
    FAILED,
    LINK_ONLY,
    MediaAssetRecord,
    MediaRegistry,
    MediaRegistryError,
    NOT_ATTEMPTED,
    RIGHTS_ALLOWED,
    RIGHTS_CC0,
    RIGHTS_LICENSED,
    RIGHTS_OWNED,
    RIGHTS_PUBLIC_DOMAIN,
    RIGHTS_UNKNOWN,
    SKIPPED_NO_RIGHTS,
)
from .service import MediaImportResult, MediaReadiness, MediaService
from .verify import (
    AUDIO,
    DEFERRED,
    EXT_EXPECTED_KIND,
    FAILED as CHECK_FAILED,
    IMAGE,
    UNKNOWN_KIND,
    VERIFIED,
    FileCheckResult,
    VIDEO,
    compute_sha256,
    kind_from_extension,
    sniff,
    verify_bytes,
    verify_file,
)

# ---- 兼容阶段 2 的授权常量命名 ----
LICENSE_UNKNOWN = RIGHTS_UNKNOWN
LICENSE_OWNED = RIGHTS_OWNED
LICENSE_LICENSED = RIGHTS_LICENSED
LICENSE_PUBLIC_DOMAIN = RIGHTS_PUBLIC_DOMAIN
LICENSE_CC0 = RIGHTS_CC0
ALL_LICENSES = ALL_RIGHTS
PUBLISH_ALLOWED_LICENSES = RIGHTS_ALLOWED

MEDIA_KINDS = (IMAGE, VIDEO, AUDIO)


class MediaError(Exception):
    """素材层错误。"""


class DownloadDisabledError(MediaError):
    """当前配置禁止从网络下载素材（阶段 2 默认行为）。"""


def is_publish_allowed(license_status: str) -> bool:
    """授权状态是否允许自动发布。"""
    return str(license_status or "").strip().lower() in PUBLISH_ALLOWED_LICENSES


@dataclass
class MediaAsset:
    """轻量素材对象（不持久化）。"""

    kind: str
    source_url: str
    license_status: str = LICENSE_UNKNOWN
    path: Optional[str] = None
    sha256: Optional[str] = None
    content_type: str = ""
    size_bytes: int = 0
    failure_reason: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def publish_allowed(self) -> bool:
        return is_publish_allowed(self.license_status)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "source_url": self.source_url,
            "license_status": self.license_status,
            "path": self.path,
            "sha256": self.sha256,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "publish_allowed": self.publish_allowed,
            "failure_reason": self.failure_reason,
            "extra": dict(self.extra),
        }


class MediaArchiver:
    """把字节写入本地目录并计算哈希（轻量版，不做权益判断）。"""

    def __init__(self, media_dir: str | Path, *, download_enabled: bool = False,
                 default_license: str = LICENSE_UNKNOWN) -> None:
        self.media_dir = Path(media_dir)
        self.download_enabled = bool(download_enabled)
        self.default_license = default_license

    def archive_bytes(
        self,
        data: bytes,
        *,
        kind: str,
        source_url: str,
        filename: str,
        license_status: Optional[str] = None,
        content_type: str = "",
        extra: Optional[Dict[str, Any]] = None,
        origin: str = "download",
    ) -> MediaAsset:
        origin_norm = str(origin or "download").strip().lower()
        if origin_norm not in {"download", "local_import"}:
            raise MediaError(f"未知归档来源：{origin}")
        # 网络下载仍受 download_enabled 守卫；自有/已购本地导入不是下载，允许落盘。
        if origin_norm == "download" and not self.download_enabled:
            raise DownloadDisabledError(
                "media.download_enabled=false，当前不允许下载素材"
            )
        if kind not in MEDIA_KINDS:
            raise MediaError(f"未知素材类型：{kind}")
        if not data:
            raise MediaError("素材内容为空，拒绝归档")

        digest = compute_sha256(data)
        sub = ensure_dir(self.media_dir / kind) / digest[:2]
        ensure_dir(sub)
        target = Path(sub) / f"{digest[:16]}_{filename}"
        target.write_bytes(data)

        return MediaAsset(
            kind=kind,
            source_url=source_url,
            license_status=(license_status or self.default_license),
            path=str(target),
            sha256=digest,
            content_type=content_type,
            size_bytes=len(data),
            extra=extra or {},
        )


__all__ = [
    # 持久化登记（阶段 3）
    "MediaRegistry", "MediaRegistryError", "MediaAssetRecord",
    "MediaService", "MediaImportResult", "MediaReadiness",
    # 文件检查
    "verify_bytes", "verify_file", "sniff", "compute_sha256", "kind_from_extension",
    "FileCheckResult", "VERIFIED", "CHECK_FAILED", "DEFERRED",
    "IMAGE", "VIDEO", "AUDIO", "UNKNOWN_KIND", "EXT_EXPECTED_KIND",
    # 状态与权益
    "NOT_ATTEMPTED", "DOWNLOADED", "FAILED", "SKIPPED_NO_RIGHTS", "LINK_ONLY",
    "RIGHTS_UNKNOWN", "RIGHTS_OWNED", "RIGHTS_LICENSED",
    "RIGHTS_PUBLIC_DOMAIN", "RIGHTS_CC0", "RIGHTS_ALLOWED", "ALL_RIGHTS",
    # 兼容旧接口
    "MediaAsset", "MediaArchiver", "MediaError", "DownloadDisabledError",
    "is_publish_allowed", "MEDIA_KINDS",
    "LICENSE_UNKNOWN", "LICENSE_OWNED", "LICENSE_LICENSED",
    "LICENSE_PUBLIC_DOMAIN", "LICENSE_CC0", "ALL_LICENSES",
    "PUBLISH_ALLOWED_LICENSES",
]
