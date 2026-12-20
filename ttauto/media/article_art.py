"""图文配图优先级：合格抖音图优先，不足再用 AI 自有配图。

合格抖音图 = 已有明确授权 AND 成功去掉 logo。
授权不明的不得因「优先」进入自动发布；授权标记不得改写。
AI 图是自有来源补充，不是权益闸门的绕过；失败或不合格则不发。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ai_illustration import IllustrationOutcome, IllustrationService
from .logo_strip import (
    LOGO_PAYLOAD_KEY,
    STATUS_CLEARED,
    STATUS_FAILED,
    LogoBatchResult,
    LogoStripService,
    logo_cleared,
    needs_logo_clear,
)
from .service import MediaReadiness
from .art_candidates import recheck_registered_images, selected_ai_image


SOURCE_DOUYIN = "douyin"
SOURCE_AI = "ai_illustration"
SOURCE_OTHER_OWNED = "owned_or_licensed"
SOURCE_NONE = "none"


@dataclass
class MaterialDecision:
    """一次图文配图决策，供流水线与审计使用。"""

    source: str = SOURCE_NONE
    readiness: Optional[MediaReadiness] = None
    logo: Optional[LogoBatchResult] = None
    illustration: Optional[IllustrationOutcome] = None
    publish_asset_ids: List[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "publish_asset_ids": list(self.publish_asset_ids),
            "reason": self.reason,
            "logo": self.logo.to_dict() if self.logo is not None else None,
            "illustration": (
                self.illustration.to_dict() if self.illustration is not None else None
            ),
        }


def _clone_readiness(
    readiness: Optional[MediaReadiness],
    *,
    candidates: Optional[List[Any]] = None,
) -> Optional[MediaReadiness]:
    if readiness is None:
        return None
    new_candidates = list(candidates) if candidates is not None else list(readiness.candidates)
    return MediaReadiness(
        trend_id=readiness.trend_id,
        assets=list(readiness.assets),
        candidates=new_candidates,
        blocked=list(readiness.blocked),
        link_only=list(readiness.link_only),
    )


def _file_bytes(asset: Any) -> Optional[bytes]:
    path = str(getattr(asset, "local_path", "") or "")
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return p.read_bytes()
    except OSError:
        return None


def filter_logo_candidates(
    readiness: Optional[MediaReadiness],
    logo_service: Optional[LogoStripService],
    *,
    media_service: Any = None,
) -> Tuple[Optional[MediaReadiness], Optional[LogoBatchResult]]:
    """从发布候选中排除「需要去 logo 但未成功」的素材。授权标记不动。

    logo_service 为 None 时仍执行过滤：无法核验即排除（失败关闭、收紧）。
    不要求去 logo 的候选（非抖音来源、已有成功记录）保留。
    去 logo 成功且带新文件时，登记派生素材（授权字段原样复制），原图不改标记、不进入候选。
    """
    if readiness is None:
        return None, None
    service = logo_service or LogoStripService()
    batch = service.evaluate(readiness.candidates, read_bytes=_file_bytes)
    usable = set(batch.usable_ids)
    kept = []
    for asset in readiness.candidates:
        aid = str(getattr(asset, "asset_id", "") or "")
        if aid not in usable:
            continue
        if needs_logo_clear(asset) and not logo_cleared(asset):
            outcome = next((o for o in batch.outcomes if o.asset_id == aid), None)
            if outcome is None or not outcome.ok:
                if aid not in batch.excluded_ids:
                    batch.excluded_ids.append(aid)
                continue
            # 成功：落盘为派生素材，原图保留原授权标记但不进入发布候选
            if outcome.data and media_service is not None:
                derived = persist_stripped_asset(media_service, asset, outcome)
                if derived is None:
                    if aid not in batch.excluded_ids:
                        batch.excluded_ids.append(aid)
                    if aid in batch.usable_ids:
                        batch.usable_ids.remove(aid)
                    continue
                kept.append(derived)
                if derived.asset_id not in batch.usable_ids:
                    batch.usable_ids.append(derived.asset_id)
                if aid not in batch.excluded_ids:
                    batch.excluded_ids.append(aid)
                if aid in batch.usable_ids:
                    batch.usable_ids.remove(aid)
                continue
            # 无 media_service 时不能证明新文件已落盘，收紧为排除
            if aid not in batch.excluded_ids:
                batch.excluded_ids.append(aid)
            continue
        kept.append(asset)
    return _clone_readiness(readiness, candidates=kept), batch



def _license_kwargs(asset: Any) -> Dict[str, Any]:
    """原样复制 12 列授权字段，不推断、不改写。"""
    names = (
        "rights_holder", "license_type", "license_source",
        "license_document_path", "license_document_sha256",
        "license_valid_from", "license_valid_until", "license_territory",
        "allowed_uses", "attribution_required", "attribution_text",
        "portrait_rights_status",
    )
    out = {}
    for n in names:
        if isinstance(asset, dict):
            out[n] = asset.get(n)
        else:
            out[n] = getattr(asset, n, None)
    return out


def persist_stripped_asset(media_service: Any, asset: Any, outcome: Any) -> Optional[Any]:
    """把去 logo 成功的新文件登记为派生素材：授权标记与原图相同，不改原图。

    新记录带 logo_strip=cleared，不再要求二次去除。原图 rights_status 保持不变，
    也不再进入发布候选（由调用方按 excluded 过滤）。
    """
    if media_service is None or not outcome or not outcome.ok or not outcome.data:
        return None
    from .logo_strip import LOGO_PAYLOAD_KEY, STATUS_CLEARED
    from ttauto.timeutil import now_iso
    rights = str(getattr(asset, "rights_status", "") or "")
    evidence = str(getattr(asset, "license_evidence", "") or "")
    restrictions = str(getattr(asset, "usage_restrictions", "") or "")
    trend_id = getattr(asset, "trend_id", None)
    platform = str(getattr(asset, "source_platform", "") or "")
    parent = str(getattr(asset, "asset_id", "") or "")
    source_url = str(getattr(asset, "source_url", "") or "") or f"logo-stripped://{parent}"
    try:
        result = media_service.import_asset(
            source_url=source_url + "#logo_stripped",
            media_type=str(getattr(asset, "media_type", "") or "image"),
            trend_id=trend_id,
            rights_status=rights,
            license_evidence=evidence,
            usage_restrictions=restrictions,
            source_platform=platform,
            data=outcome.data,
            filename=f"logo_stripped_{outcome.new_sha256[:12]}.png",
            content_type=str(getattr(asset, "content_type", "") or "image/png"),
            reason="logo_strip",
            **_license_kwargs(asset),
        )
    except Exception:
        return None
    record = getattr(result, "record", None)
    if record is None or not getattr(record, "publish_candidate", False):
        return None
    # 标记已清除，避免再被 needs_logo_clear 拦住
    registry = getattr(media_service, "registry", None)
    extra = {
        LOGO_PAYLOAD_KEY: {
            "status": STATUS_CLEARED,
            "parent_asset_id": parent,
            "stripped_sha256": outcome.new_sha256,
            "stripped_at": now_iso(getattr(media_service, "timezone", "Asia/Shanghai")),
        },
        "logo_strip_required": False,
    }
    try:
        if registry is None:
            return None  # 无法把 cleared 标记持久化，失败关闭
        if hasattr(registry, "set_payload"):
            record = registry.set_payload(record.asset_id, extra)
        elif hasattr(registry, "update_payload"):
            registry.update_payload(record.asset_id, extra)
            record = registry.get(record.asset_id) or record
        else:
            return None
        payload = getattr(record, "payload", None) or {}
        strip = payload.get(LOGO_PAYLOAD_KEY) if isinstance(payload, dict) else None
        if not (isinstance(strip, dict) and strip.get("status") == STATUS_CLEARED):
            return None
    except Exception:
        return None
    return record


def apply_article_art_priority(
    media_service: Any,
    topic: Any,
    *,
    draft: Any = None,
    readiness: Optional[MediaReadiness] = None,
    requires_media: bool = False,
    content_type: str = "",
    task_id: str = "",
    timezone: str = "Asia/Shanghai",
    logo_service: Optional[LogoStripService] = None,
    illustrator: Optional[IllustrationService] = None,
) -> MaterialDecision:
    """按「合格抖音图优先，不足再用 AI 图」做决策。

    仅在图文需要素材时尝试 AI。既有素材授权标记一律不改。
    illustrator 为 None 时不尝试 AI，行为与接入前一致（不断言放宽）。
    """
    decision = MaterialDecision(readiness=readiness)

    # 基础候选不等于结构化授权通过。先查授权，再允许任何素材处理。
    # 对派生文件再次核验，不能继承原文件的通过结论。
    def eligible(value):
        if value is None:
            return None
        from content_quality.license_policy import structured_publish_candidate
        from ttauto.timeutil import today
        registry = getattr(media_service, "registry", None)
        columns = registry.available_license_columns() if registry is not None else None
        checked_on = today(timezone)
        return _clone_readiness(value, candidates=recheck_registered_images(
            value.candidates, registry, value.trend_id,
            lambda asset: structured_publish_candidate(
                asset, columns=columns, today=checked_on,
                require_commercial=True, require_adaptation=True, verify_files=True)))

    try:
        verified = eligible(readiness)
        filtered, logo_batch = filter_logo_candidates(verified, logo_service, media_service=media_service)
        decision.logo = logo_batch
        decision.readiness = eligible(filtered)
    except Exception:
        decision.readiness = _clone_readiness(readiness, candidates=[])
        decision.reason = "素材授权核验不可用，停止选图和AI配图"
        return decision

    if decision.readiness is not None and decision.readiness.has_candidate:
        decision.source = SOURCE_DOUYIN if _any_needs_or_was_douyin(decision.readiness) else SOURCE_OTHER_OWNED
        decision.publish_asset_ids = [
            str(a.asset_id) for a in decision.readiness.candidates if getattr(a, "asset_id", None)
        ]
        decision.reason = "使用已授权且（如需）已去 logo 的既有素材"
        return decision

    # 不足：再尝试 AI。未注入 illustrator 则保持原行为（无候选、失败关闭）。
    should_ai = (
        requires_media
        and content_type == "article"
        and illustrator is not None
    )
    if not should_ai:
        decision.source = SOURCE_NONE
        decision.reason = "无合格已授权素材，且未尝试 AI 配图"
        return decision

    bind_id = ""
    if isinstance(topic, dict):
        bind_id = str(topic.get("trend_id") or "").strip()
    if not bind_id:
        bind_id = str(task_id or "").strip()

    outcome = illustrator.ensure_for_topic(
        media_service,
        topic or {},
        draft=draft,
        timezone=timezone,
        bind_id=bind_id,
        task_id=str(task_id or "").strip(),
    )
    decision.illustration = outcome
    if not outcome.ok:
        decision.source = SOURCE_NONE
        decision.reason = f"无合格抖音/已授权素材，AI 配图失败关闭：{outcome.reason}"
        return decision

    # AI 返回成功不代表候选通过；只考虑返回ID与重新读取、核验的图片交集。
    if media_service is not None and bind_id:
        try:
            refreshed = media_service.readiness(bind_id)
            verified = eligible(refreshed)
            selected = _clone_readiness(verified, candidates=selected_ai_image(
                verified.candidates, outcome.asset_id)) if verified is not None else None
            filtered2, logo2 = filter_logo_candidates(selected, logo_service, media_service=media_service)
            decision.readiness = eligible(filtered2)
            if logo2 is not None and decision.logo is not None:
                decision.logo.outcomes.extend(logo2.outcomes)
            elif logo2 is not None:
                decision.logo = logo2
        except Exception:
            decision.readiness = _clone_readiness(readiness, candidates=[])
            decision.reason = "AI配图复核不可用，失败关闭"
            return decision
    if decision.readiness is not None:
        decision.readiness = _clone_readiness(decision.readiness, candidates=selected_ai_image(
            decision.readiness.candidates, outcome.asset_id))
    if decision.readiness is not None and decision.readiness.has_candidate:
        decision.source = SOURCE_AI
        decision.publish_asset_ids = [a.asset_id for a in decision.readiness.candidates]
        decision.reason = "既有素材无合格候选，已改用带来源记录与 AI 标识的自有配图"
        return decision

    decision.source = SOURCE_NONE
    decision.reason = "AI 配图已生成但未进入发布候选，失败关闭"
    return decision


def _any_needs_or_was_douyin(readiness: MediaReadiness) -> bool:
    for a in readiness.candidates:
        if needs_logo_clear(a):
            return True
        payload = getattr(a, "payload", None) or {}
        if isinstance(payload, dict) and payload.get(LOGO_PAYLOAD_KEY, {}).get("status") == STATUS_CLEARED:
            return True
        plat = str(getattr(a, "source_platform", "") or "").lower()
        if plat in {"douyin", "tiktok", "抖音", "iesdouyin", "aweme"}:
            return True
    return False


__all__ = [
    "MaterialDecision",
    "SOURCE_AI",
    "SOURCE_DOUYIN",
    "SOURCE_NONE",
    "SOURCE_OTHER_OWNED",
    "apply_article_art_priority",
    "filter_logo_candidates",
]
