"""去 logo：发布前必要步骤，不是授权替代。

项目负责人验收要求：
- 优先使用「已有明确授权并且成功去掉 logo」的抖音图；否则不用、改走 AI 配图。
- 授权不明的素材不得因「优先抖音」进入自动发布，授权标记不得被改写。
- 去不掉或无法核验去除结果的，该素材不得作为发布候选，失败关闭。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

# 需要去 logo 才能发布的来源（抖音 / TikTok）。大小写不敏感。
DOUYIN_PLATFORMS = frozenset({
    "douyin", "tiktok", "抖音", "iesdouyin", "aweme", "douyin_web",
})
_DOUYIN_URL_MARKERS = ("douyin.com", "iesdouyin", "tiktok.com", "douyinvod")

#: payload 里记录去 logo 过程的键；不是授权字段，不得写入 rights_status。
LOGO_PAYLOAD_KEY = "logo_strip"

STATUS_CLEARED = "cleared"
STATUS_FAILED = "failed"
STATUS_NOT_ATTEMPTED = "not_attempted"
STATUS_NOT_REQUIRED = "not_required"

# 失败关闭码（供测试与流水线记录，不改变既有错误码语义）
LOGO_STRIP_FAILED = "LOGO_STRIP_FAILED"
LOGO_STRIP_UNVERIFIED = "LOGO_STRIP_UNVERIFIED"
LOGO_STRIP_NOT_CONFIGURED = "LOGO_STRIP_NOT_CONFIGURED"


class LogoStripError(Exception):
    """去 logo 失败（失败关闭，不放行原图）。"""


class LogoStripper(Protocol):
    """可注入的去 logo 后端。默认实现无法核验成功，必须失败关闭。"""

    def strip(self, data: bytes, *, asset: Any) -> "StripRaw":
        ...


@dataclass
class StripRaw:
    ok: bool
    reason: str = ""
    code: str = ""
    data: bytes = b""


@dataclass
class StripOutcome:
    asset_id: str
    required: bool
    ok: bool
    code: str = ""
    reason: str = ""
    new_sha256: str = ""
    data: bytes = b""


@dataclass
class LogoBatchResult:
    """一次就绪度过滤的结果。不改授权标记，只给出可发布的候选集合。"""

    outcomes: List[StripOutcome] = field(default_factory=list)
    usable_ids: List[str] = field(default_factory=list)
    excluded_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "usable_ids": list(self.usable_ids),
            "excluded_ids": list(self.excluded_ids),
            "outcomes": [
                {
                    "asset_id": o.asset_id,
                    "required": o.required,
                    "ok": o.ok,
                    "code": o.code,
                    "reason": o.reason,
                    "new_sha256": o.new_sha256,
                    "has_data": bool(o.data),
                }
                for o in self.outcomes
            ],
        }


class FailClosedStripper:
    """默认后端：无法可靠核验去 logo 结果，一律失败关闭。

    不得假装裁切角落就算成功——漏检会把带 logo 的图发出去。
    测试夹具注入可成功的替身；真实可核验后端需另行授权接入。
    """

    def strip(self, data: bytes, *, asset: Any) -> StripRaw:
        return StripRaw(
            ok=False,
            code=LOGO_STRIP_NOT_CONFIGURED,
            reason="未配置可核验的去 logo 后端，无法证明 logo 已去掉，失败关闭",
        )


def _platform_of(asset: Any) -> str:
    return str(getattr(asset, "source_platform", "") or "").strip().lower()


def _url_of(asset: Any) -> str:
    return str(getattr(asset, "source_url", "") or "").strip().lower()


def _payload_of(asset: Any) -> Dict[str, Any]:
    raw = getattr(asset, "payload", None) or {}
    return raw if isinstance(raw, dict) else {}


def needs_logo_clear(asset: Any) -> bool:
    """该素材是否必须先去掉 logo 才能进入发布候选。

    只依据来源判断，不把「授权不明」改写成需要去 logo 即可发布：
    授权闸门在更外层，本函数不看、不改 rights_status。
    """
    payload = _payload_of(asset)
    if payload.get("logo_strip_required") is True:
        return True
    if payload.get("logo_strip_required") is False:
        return False
    plat = _platform_of(asset)
    if plat in {p.lower() for p in DOUYIN_PLATFORMS}:
        return True
    url = _url_of(asset)
    return any(m in url for m in _DOUYIN_URL_MARKERS)


def logo_cleared(asset: Any) -> bool:
    """是否已有可核验的去 logo 成功记录。无法核验即视为未清除。"""
    if not needs_logo_clear(asset):
        return True
    payload = _payload_of(asset)
    record = payload.get(LOGO_PAYLOAD_KEY) or {}
    if not isinstance(record, dict):
        return False
    return str(record.get("status") or "") == STATUS_CLEARED


def _rights_allowed(asset: Any) -> bool:
    flag = getattr(asset, "rights_allowed", None)
    if flag is not None:
        return bool(flag)
    status = str(getattr(asset, "rights_status", "") or "").strip().lower()
    return status in {"owned", "licensed", "public_domain", "cc0"}


class LogoStripService:
    """对「已授权」候选做去 logo，返回过滤后的可用 id。

    - 不改 rights_status / 授权台账。
    - 未授权素材根本不进入本过程（由权益闸门拦截，回退到 AI 配图）。
    - 需要去 logo 但未成功的，从发布候选中排除（收紧，不放宽）。
    """

    def __init__(self, stripper: Optional[LogoStripper] = None) -> None:
        self.stripper: LogoStripper = stripper or FailClosedStripper()

    def evaluate(
        self,
        assets: Sequence[Any],
        *,
        read_bytes: Optional[Callable[[Any], Optional[bytes]]] = None,
    ) -> LogoBatchResult:
        result = LogoBatchResult()
        for asset in assets:
            aid = str(getattr(asset, "asset_id", "") or "")
            required = needs_logo_clear(asset)
            if not required:
                result.outcomes.append(StripOutcome(
                    asset_id=aid, required=False, ok=True,
                    code="", reason="来源不要求去 logo",
                ))
                result.usable_ids.append(aid)
                continue
            # 未授权：不去改标记、不尝试把原图变成可发布，直接排除。
            if not _rights_allowed(asset):
                result.outcomes.append(StripOutcome(
                    asset_id=aid, required=True, ok=False,
                    code="LOGO_STRIP_SKIPPED_NO_RIGHTS",
                    reason="权益未通过，不去 logo、不进入发布候选（授权标记不变）",
                ))
                result.excluded_ids.append(aid)
                continue
            if logo_cleared(asset):
                result.outcomes.append(StripOutcome(
                    asset_id=aid, required=True, ok=True,
                    code="", reason="已有去 logo 成功记录",
                ))
                result.usable_ids.append(aid)
                continue
            raw = None
            if read_bytes is not None:
                try:
                    raw = read_bytes(asset)
                except Exception as exc:  # noqa: BLE001 — 读失败即关闭
                    result.outcomes.append(StripOutcome(
                        asset_id=aid, required=True, ok=False,
                        code=LOGO_STRIP_FAILED,
                        reason=f"读取原图失败，无法去 logo：{exc}",
                    ))
                    result.excluded_ids.append(aid)
                    continue
            if not raw:
                result.outcomes.append(StripOutcome(
                    asset_id=aid, required=True, ok=False,
                    code=LOGO_STRIP_UNVERIFIED,
                    reason="没有可处理的文件，无法核验去 logo，失败关闭",
                ))
                result.excluded_ids.append(aid)
                continue
            try:
                stripped = self.stripper.strip(raw, asset=asset)
            except Exception as exc:  # noqa: BLE001
                stripped = StripRaw(
                    ok=False, code=LOGO_STRIP_FAILED,
                    reason=f"去 logo 后端异常，失败关闭：{exc}",
                )
            if not stripped or not stripped.ok or not stripped.data:
                result.outcomes.append(StripOutcome(
                    asset_id=aid, required=True, ok=False,
                    code=stripped.code if stripped else LOGO_STRIP_FAILED,
                    reason=(stripped.reason if stripped else "去 logo 失败")
                    or "去 logo 未成功，该素材不得发布",
                ))
                result.excluded_ids.append(aid)
                continue
            new_sha = hashlib.sha256(stripped.data).hexdigest()
            result.outcomes.append(StripOutcome(
                asset_id=aid, required=True, ok=True,
                code="", reason="去 logo 成功",
                new_sha256=new_sha,
                data=bytes(stripped.data),
            ))
            result.usable_ids.append(aid)
        return result


__all__ = [
    "DOUYIN_PLATFORMS",
    "FailClosedStripper",
    "LOGO_PAYLOAD_KEY",
    "LOGO_STRIP_FAILED",
    "LOGO_STRIP_NOT_CONFIGURED",
    "LOGO_STRIP_UNVERIFIED",
    "LogoBatchResult",
    "LogoStripError",
    "LogoStripService",
    "LogoStripper",
    "STATUS_CLEARED",
    "STATUS_FAILED",
    "STATUS_NOT_ATTEMPTED",
    "STATUS_NOT_REQUIRED",
    "StripOutcome",
    "StripRaw",
    "logo_cleared",
    "needs_logo_clear",
]
