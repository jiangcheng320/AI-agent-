"""素材服务：登记、授权闸门、文件校验、归档与候选筛选。

核心纪律：
    * 授权状态不通过（含默认 ``unknown``）→ **只登记来源与链接，不保存文件**，
      也绝不进入发布候选。
    * 文件校验失败 → 记为 ``FAILED``，不进入候选。
    * 视频缺少 FFmpeg → 校验状态为 ``DEFERRED`` 并注明未完成的检查项。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..paths import ensure_dir
from ..timeutil import now_iso
from . import verify
from .registry import (
    DOWNLOADED,
    FAILED,
    LINK_ONLY,
    MediaAssetRecord,
    MediaRegistry,
    MediaRegistryError,
    NOT_ATTEMPTED,
    RIGHTS_ALLOWED,
    RIGHTS_UNKNOWN,
    SKIPPED_NO_RIGHTS,
)

logger = logging.getLogger("ttauto.media.service")


@dataclass
class MediaImportResult:
    record: MediaAssetRecord
    created: bool
    saved_file: bool

    def to_dict(self) -> Dict[str, Any]:
        return {"created": self.created, "saved_file": self.saved_file,
                "asset": self.record.to_dict()}


@dataclass
class MediaReadiness:
    """某个选题的素材就绪度。"""

    trend_id: str
    assets: List[MediaAssetRecord] = field(default_factory=list)
    candidates: List[MediaAssetRecord] = field(default_factory=list)
    blocked: List[MediaAssetRecord] = field(default_factory=list)
    link_only: List[MediaAssetRecord] = field(default_factory=list)

    @property
    def has_candidate(self) -> bool:
        return bool(self.candidates)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trend_id": self.trend_id,
            "total": len(self.assets),
            "candidate_count": len(self.candidates),
            "blocked_count": len(self.blocked),
            "link_only_count": len(self.link_only),
            "candidate_asset_ids": [a.asset_id for a in self.candidates],
            "blocked": [{"asset_id": a.asset_id, "rights_status": a.rights_status,
                         "reason": a.failure_reason or "权益未通过"} for a in self.blocked],
            "has_candidate": self.has_candidate,
        }


class MediaService:
    """素材登记与权益闸门。"""

    def __init__(
        self,
        registry: MediaRegistry,
        *,
        media_dir: str | Path,
        allowed_image_ext: Optional[List[str]] = None,
        allowed_video_ext: Optional[List[str]] = None,
        max_file_size_mb: int = 50,
        timezone: str = "Asia/Shanghai",
        require_media_for: Optional[List[str]] = None,
        ffmpeg_path: str = "",
    ) -> None:
        self.registry = registry
        self.media_dir = Path(media_dir)
        self.allowed_image_ext = allowed_image_ext or ["jpg", "jpeg", "png", "webp", "gif"]
        self.allowed_video_ext = allowed_video_ext or ["mp4", "mov", "webm", "mkv"]
        self.max_file_size_mb = int(max_file_size_mb)
        self.timezone = timezone
        self.require_media_for = require_media_for or ["article", "video"]
        self.ffmpeg_path = ffmpeg_path

    # ------------------------------------------------------------------
    def allowed_kinds(self, media_type: str) -> Tuple[str, ...]:
        if media_type == verify.IMAGE:
            return (verify.IMAGE,)
        if media_type == verify.VIDEO:
            return (verify.VIDEO,)
        return (verify.IMAGE, verify.VIDEO, verify.AUDIO)

    def requires_media(self, content_type: str) -> bool:
        return content_type in self.require_media_for

    # ------------------------------------------------------------------
    def import_asset(
        self,
        *,
        source_url: str,
        media_type: str,
        trend_id: Optional[str] = None,
        rights_status: str = RIGHTS_UNKNOWN,
        license_evidence: str = "",
        usage_restrictions: str = "",
        source_platform: str = "",
        local_file: Optional[str | Path] = None,
        data: Optional[bytes] = None,
        filename: str = "",
        content_type: str = "",
        reason: str = "",
        # ---- V4.2-B2-1a：12 个授权扩展字段，默认 None（不推断、不预填）----
        rights_holder: Optional[str] = None,
        license_type: Optional[str] = None,
        license_source: Optional[str] = None,
        license_document_path: Optional[str] = None,
        license_document_sha256: Optional[str] = None,
        license_valid_from: Optional[str] = None,
        license_valid_until: Optional[str] = None,
        license_territory: Optional[str] = None,
        allowed_uses: Optional[str] = None,
        attribution_required: Optional[int] = None,
        attribution_text: Optional[str] = None,
        portrait_rights_status: Optional[str] = None,
    ) -> MediaImportResult:
        """登记一份素材。

        - 提供 ``local_file`` 或 ``data`` 且权益通过 → 校验并归档到 media 目录。
        - 未提供文件 → 只登记链接（``LINK_ONLY``）。
        - 权益不通过 → 只登记链接，**即使提供了文件也不保存**。

        12 个授权字段一律**原样透传**：本层不做任何推断、不补默认值、
        不因为 ``rights_status`` 看起来"够了"就顺手填一个 ``license_type``。
        """
        license_kw = {
            "rights_holder": rights_holder,
            "license_type": license_type,
            "license_source": license_source,
            "license_document_path": license_document_path,
            "license_document_sha256": license_document_sha256,
            "license_valid_from": license_valid_from,
            "license_valid_until": license_valid_until,
            "license_territory": license_territory,
            "allowed_uses": allowed_uses,
            "attribution_required": attribution_required,
            "attribution_text": attribution_text,
            "portrait_rights_status": portrait_rights_status,
        }
        rights = (rights_status or RIGHTS_UNKNOWN).lower()
        payload: Dict[str, Any] = {
            "trend_id": trend_id,
            "source_platform": source_platform,
            "imported_at": now_iso(self.timezone),
            "declared_media_type": media_type,
        }

        # 1) 取字节
        raw: Optional[bytes] = None
        name = filename
        if data is not None:
            raw = bytes(data)
        elif local_file is not None:
            p = Path(local_file)
            if not p.is_file():
                return self._register_link_only(
                    source_url=source_url, media_type=media_type, trend_id=trend_id,
                    rights_status=rights, license_evidence=license_evidence,
                    usage_restrictions=usage_restrictions, source_platform=source_platform,
                    reason=f"本地文件不存在：{p}", payload=payload, content_type=content_type,
                    **license_kw,
                )
            try:
                raw = p.read_bytes()
            except OSError as exc:
                return self._register_link_only(
                    source_url=source_url, media_type=media_type, trend_id=trend_id,
                    rights_status=rights, license_evidence=license_evidence,
                    usage_restrictions=usage_restrictions, source_platform=source_platform,
                    reason=f"本地文件读取失败：{exc}", payload=payload,
                    content_type=content_type, **license_kw,
                )
            name = name or p.name
            payload["original_path"] = str(p)

        # 2) 权益闸门：不通过 → 只登记链接，绝不保存文件
        if rights not in RIGHTS_ALLOWED:
            return self._register_link_only(
                source_url=source_url, media_type=media_type, trend_id=trend_id,
                rights_status=rights, license_evidence=license_evidence,
                usage_restrictions=usage_restrictions, source_platform=source_platform,
                reason=(reason or
                        f"授权状态为 {rights!r}，未获授权，仅登记来源与链接，不保存文件"),
                payload=payload, content_type=content_type, **license_kw,
            )

        # 3) 没有文件 → 登记链接
        if raw is None:
            return self._register_link_only(
                source_url=source_url, media_type=media_type, trend_id=trend_id,
                rights_status=rights, license_evidence=license_evidence,
                usage_restrictions=usage_restrictions, source_platform=source_platform,
                reason=reason or "未提供素材文件，仅登记来源",
                payload=payload, content_type=content_type,
                download_status=NOT_ATTEMPTED, **license_kw,
            )

        # 4) 文件校验
        check = verify.verify_bytes(
            raw, filename=name, declared_kind=media_type,
            max_size_mb=self.max_file_size_mb, allowed_kinds=self.allowed_kinds(media_type),
            ffmpeg_path=self.ffmpeg_path, timezone=self.timezone,
        )
        payload["file_check"] = check.to_dict()

        if not check.ok:
            result = self._register_link_only(
                source_url=source_url, media_type=media_type, trend_id=trend_id,
                rights_status=rights, license_evidence=license_evidence,
                usage_restrictions=usage_restrictions, source_platform=source_platform,
                reason="文件校验失败：" + "；".join(check.errors),
                payload=payload, content_type=content_type,
                download_status=FAILED,
                sha256=check.sha256,
                size_bytes=check.size_bytes,
                verification_status=check.status,
                verification_notes="；".join(check.errors),
                **license_kw,
            )
            logger.warning("素材校验失败：%s -> %s", source_url, check.errors)
            return result

        # 5) 归档
        saved = self._store_bytes(raw, kind=media_type, sha256=check.sha256, filename=name)
        record, created = self.registry.register(
            source_url=source_url,
            media_type=media_type,
            trend_id=trend_id,
            local_path=str(saved),
            sha256=check.sha256,
            content_type=check.sniffed_mime,
            size_bytes=check.size_bytes,
            download_status=DOWNLOADED,
            rights_status=rights,
            license_evidence=license_evidence,
            usage_restrictions=usage_restrictions,
            verification_status=check.status,
            verification_notes="；".join(check.notes + check.deferred_checks),
            source_platform=source_platform,
            payload=payload,
            **license_kw,
        )
        return MediaImportResult(record=record, created=created, saved_file=True)

    # ------------------------------------------------------------------
    def _store_bytes(self, data: bytes, *, kind: str, sha256: str, filename: str) -> Path:
        # S.5：合格自有/已购素材落盘走 MediaArchiver.archive_bytes（此前生产 0 调用者）。
        # 本地导入不是网络下载，即使 download_enabled=false 也允许归档；不打开下载开关。
        from ttauto.media import MediaArchiver, MediaError

        safe_name = Path(filename).name if filename else "asset.bin"
        archiver = MediaArchiver(self.media_dir, download_enabled=False)
        asset = archiver.archive_bytes(
            data,
            kind=kind,
            source_url=f"local-import://{safe_name}",
            filename=safe_name,
            origin="local_import",
        )
        if not asset.path:
            raise MediaError("archive_bytes 未返回落盘路径")
        if asset.sha256 and sha256 and asset.sha256 != sha256:
            raise MediaError(
                f"归档哈希不一致：verify={sha256} archive={asset.sha256}"
            )
        return Path(asset.path)

    def _register_link_only(
        self,
        *,
        source_url: str,
        media_type: str,
        trend_id: Optional[str],
        rights_status: str,
        license_evidence: str,
        usage_restrictions: str,
        source_platform: str,
        reason: str,
        payload: Dict[str, Any],
        content_type: str = "",
        download_status: str = LINK_ONLY,
        sha256: Optional[str] = None,
        size_bytes: int = 0,
        verification_status: str = "",
        verification_notes: str = "",
        # V4.2-B2-1a：12 个授权扩展字段原样透传（默认 None）
        rights_holder: Optional[str] = None,
        license_type: Optional[str] = None,
        license_source: Optional[str] = None,
        license_document_path: Optional[str] = None,
        license_document_sha256: Optional[str] = None,
        license_valid_from: Optional[str] = None,
        license_valid_until: Optional[str] = None,
        license_territory: Optional[str] = None,
        allowed_uses: Optional[str] = None,
        attribution_required: Optional[int] = None,
        attribution_text: Optional[str] = None,
        portrait_rights_status: Optional[str] = None,
    ) -> MediaImportResult:
        if download_status == LINK_ONLY and rights_status not in RIGHTS_ALLOWED:
            download_status = SKIPPED_NO_RIGHTS
        record, created = self.registry.register(
            source_url=source_url,
            media_type=media_type,
            trend_id=trend_id,
            local_path=None,
            sha256=sha256,
            content_type=content_type,
            size_bytes=size_bytes,
            download_status=download_status,
            rights_status=rights_status,
            license_evidence=license_evidence,
            usage_restrictions=usage_restrictions,
            verification_status=verification_status,
            verification_notes=verification_notes,
            failure_reason=reason,
            source_platform=source_platform,
            payload=payload,
            rights_holder=rights_holder,
            license_type=license_type,
            license_source=license_source,
            license_document_path=license_document_path,
            license_document_sha256=license_document_sha256,
            license_valid_from=license_valid_from,
            license_valid_until=license_valid_until,
            license_territory=license_territory,
            allowed_uses=allowed_uses,
            attribution_required=attribution_required,
            attribution_text=attribution_text,
            portrait_rights_status=portrait_rights_status,
        )
        return MediaImportResult(record=record, created=created, saved_file=False)

    # ------------------------------------------------------------------
    def register_platform_media(
        self,
        *,
        source_url: str,
        media_type: str,
        trend_id: Optional[str],
        source_platform: str = "",
        usage_restrictions: str = "平台内容，转载需另行获得授权",
        reason: str = "",
    ) -> MediaImportResult:
        """登记一份来自平台（抖音/头条 CDN）的素材：只记来源，不下载。"""
        return self.import_asset(
            source_url=source_url,
            media_type=media_type,
            trend_id=trend_id,
            rights_status=RIGHTS_UNKNOWN,
            license_evidence="",
            usage_restrictions=usage_restrictions,
            source_platform=source_platform,
            reason=reason or "来源为平台 CDN，公开可访问不等于有转载许可，因此仅登记来源与链接",
        )

    # ------------------------------------------------------------------
    def bind_authorization(
        self,
        asset_id: str,
        *,
        evidence_ref: str,
        authorized_at: str,
        authorizer: str = "",
        notes: str = "",
    ) -> MediaAssetRecord:
        """为素材建立**授权台账记录**并绑定到当前文件哈希（写入 payload）。

        这是 V3.3 哈希绑定防线缺的那一半：``license_binding.verify_binding()``
        一直只读 ``payload["authorization"]``，而全项目**没有任何地方写过它** ——
        于是绑定状态在生产里恒为 ``NO_RECORD``，只产生一条 MINOR finding，
        从未真正拦下过被替换的文件。

        纪律：
            * ``evidence_ref`` + ``authorized_at`` 必填（否则记录不可追溯）；
            * 素材必须有 ``sha256``，否则"绑定"无从谈起；
            * **只写台账，不改 ``rights_status`` / ``verification_status``** ——
              建立台账 ≠ 认定授权成立，授权成不成立由策略层判定。
        """
        ref = str(evidence_ref or "").strip()
        at = str(authorized_at or "").strip()
        if not ref:
            raise MediaRegistryError("evidence_ref 必填：授权书编号/合同号/官方授权页 URL")
        if not at:
            raise MediaRegistryError("authorized_at 必填：没有授权时间就不可追溯")

        record = self.registry.get(asset_id)
        if record is None:
            raise MediaRegistryError(f"素材不存在：{asset_id}")
        if not str(record.sha256 or "").strip():
            raise MediaRegistryError(
                "素材没有记录 sha256，无法把授权绑定到具体文件（只登记链接的素材不构成授权台账）")

        updated = self.registry.set_payload(asset_id, {
            "authorization": {
                "asset_id": record.asset_id,
                "sha256": str(record.sha256),
                "rights_status": str(record.rights_status or ""),
                "license_evidence": str(record.license_evidence or ""),
                "evidence_ref": ref,
                "authorized_at": at,
                "authorizer": str(authorizer or ""),
                "notes": str(notes or ""),
            }
        })
        logger.info("素材 %s 已建立授权台账（evidence_ref=%s）", asset_id, ref)
        return updated

    # ------------------------------------------------------------------
    def readiness(self, trend_id: str) -> MediaReadiness:
        assets = self.registry.list_by_trend(trend_id)
        return MediaReadiness(
            trend_id=trend_id,
            assets=assets,
            candidates=[a for a in assets if a.publish_candidate],
            blocked=[a for a in assets if not a.rights_allowed],
            link_only=[a for a in assets if not a.file_present],
        )


__all__ = ["MediaService", "MediaImportResult", "MediaReadiness"]
