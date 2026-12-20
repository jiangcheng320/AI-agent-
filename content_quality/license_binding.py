"""§六 素材授权与素材文件的**哈希绑定**：授权是对"那一份文件"的授权。

要解决的问题
------------
``license_evidence`` 是一段自由文本（"自有素材，附授权书"）。它描述的是
**某个时刻的某个文件**。一旦发生下面任何一件事，这段文本就变成假的：

    1. 文件被替换（换了一张更好看的图）；
    2. 文件被二次裁剪/压缩，内容已变；
    3. 授权书对应的是原图，实际用的是网上下载的另一张。

在 V3.3 之前，以上三种情况**都检测不出来**：授权检查只看
``rights_status`` 与 ``license_evidence`` 两个字段，从不看文件本身。
这与 B-027（发布器相信调用方自报状态）是同一类缺陷——**把"声称"当"事实"**。

四条铁律（对应 §六 原文）
--------------------------
1. **CDN 可访问 ≠ 获得授权。** 文件能下载只证明 ``download_status=DONE``，
   与 ``rights_status`` 是两个正交维度，本模块**不因可访问而改变权益状态**。
2. **EXIF 无版权信息 ≠ 没有权利人。** 元数据缺失只说明"没写"，不说明"没人拥有"。
   本模块**从不**从文件元数据推断权益，只看显式授权记录。
3. **无授权文件不许变 VERIFIED。** 本模块是只读校验器，**没有任何写状态的入口**。
4. **授权记录必须可追溯。** 记录里必须有 ``evidence_ref``（授权书编号/合同号/
   官方授权页 URL）与``authorized_at``，否则视为未建立台账。

判定状态
--------
``BOUND_OK``          授权记录与当前文件哈希一致
``HASH_MISMATCH``     记录在，但文件已不是当初授权的那份 → **必须阻断**
``NO_RECORD``         没有任何授权记录（现状：5 条 UNKNOWN 素材即属此类）
``UNBOUND_RECORD``    有记录但没有哈希字段（历史数据，不得据此升级为已授权）
``HASH_UNAVAILABLE``  文件不存在或读不出来，无法校验绑定
"""
from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

BOUND_OK = "BOUND_OK"
HASH_MISMATCH = "HASH_MISMATCH"
NO_RECORD = "NO_RECORD"
UNBOUND_RECORD = "UNBOUND_RECORD"
HASH_UNAVAILABLE = "HASH_UNAVAILABLE"

#: 这些状态下**授权与文件是同一份**，才允许继续走后续授权判定
TRUSTED_STATES = frozenset({BOUND_OK})

#: 授权记录里必须出现的可追溯字段
REQUIRED_FIELDS = ("evidence_ref", "authorized_at")


@dataclass
class AuthorizationRecord:
    """一条授权记录。**它绑定的对象是 (asset_id, sha256)，不是"某张图"。**"""

    asset_id: str
    sha256: str = ""
    rights_status: str = ""
    license_evidence: str = ""
    #: 授权书编号 / 合同号 / 官方授权页 URL —— 缺了就无法追溯
    evidence_ref: str = ""
    authorized_at: str = ""
    authorizer: str = ""
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id, "sha256": self.sha256,
            "rights_status": self.rights_status,
            "license_evidence": self.license_evidence,
            "evidence_ref": self.evidence_ref,
            "authorized_at": self.authorized_at,
            "authorizer": self.authorizer, "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AuthorizationRecord":
        known = {k: v for k, v in (data or {}).items()
                 if k in cls.__dataclass_fields__}      # type: ignore[attr-defined]
        return cls(**known)

    @property
    def traceable(self) -> bool:
        """可追溯 = 有授权凭据引用 + 有授权时间。两者缺一即不可追溯。"""
        return all(str(getattr(self, f) or "").strip() for f in REQUIRED_FIELDS)


@dataclass
class BindingVerdict:
    asset_id: str
    state: str
    file_sha256: str = ""
    record_sha256: str = ""
    record: Optional[AuthorizationRecord] = None
    reasons: List[str] = field(default_factory=list)

    @property
    def trusted(self) -> bool:
        return self.state in TRUSTED_STATES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "asset_id": self.asset_id, "state": self.state,
            "trusted": self.trusted,
            "file_sha256": self.file_sha256,
            "record_sha256": self.record_sha256,
            "record": self.record.to_dict() if self.record else None,
            "record_traceable": bool(self.record and self.record.traceable),
            "reasons": list(self.reasons),
        }


class _Unset:
    pass


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def compute_sha256(path: Any, *, chunk: int = 1 << 20) -> str:
    """算稳定的普通文件哈希；无法确认时返回空串，由调用方拒绝。"""
    if type(chunk) is not int or chunk <= 0:
        return ""
    try:
        p = Path(str(path or ""))
        initial = p.stat()
        if not stat.S_ISREG(initial.st_mode):
            return ""
        h = hashlib.sha256()
        with p.open("rb") as fh:
            before = os.fstat(fh.fileno())
            # On Windows path stat may report creation time as ctime while
            # fstat reports change time. Compare birth time across APIs and
            # keep the complete ctime check within each API across the read.
            def comparable(info):
                identity = _file_identity(info)
                if os.name == "nt" and hasattr(info, "st_birthtime_ns"):
                    return identity[:-1] + (info.st_birthtime_ns,)
                return identity

            if comparable(initial) != comparable(before):
                return ""
            while True:
                buf = fh.read(chunk)
                if not buf:
                    break
                h.update(buf)
            if (_file_identity(before) != _file_identity(os.fstat(fh.fileno()))
                    or _file_identity(initial) != _file_identity(p.stat())):
                return ""
        return h.hexdigest()
    except (OSError, TypeError, ValueError, OverflowError):
        return ""


def load_record(asset: Any) -> Optional[AuthorizationRecord]:
    """从素材的 ``payload["authorization"]`` 读授权记录。

    放在 payload 里而不是新开一张表，是为了**零迁移**：现有库结构不动，
    没有记录就是没有记录（``NO_RECORD``），不会把历史数据误判成"已绑定"。
    """
    payload = getattr(asset, "payload", None) or {}
    raw = payload.get("authorization") if isinstance(payload, dict) else None
    if not isinstance(raw, dict) or not raw:
        return None
    rec = AuthorizationRecord.from_dict(raw)
    if not rec.asset_id:
        rec.asset_id = str(getattr(asset, "asset_id", "") or "")
    return rec


def verify_binding(asset: Any, *,
                   known_sha: Optional[str] = None) -> BindingVerdict:
    """校验"授权记录"与"当前文件"是不是同一份。

    ``known_sha`` 可传入以跳过重复计算（调用方已经算过的话）。
    传 ``None`` 时按素材的 ``local_path`` 现算。
    """
    aid = str(getattr(asset, "asset_id", "") or "")
    rec = load_record(asset)
    v = BindingVerdict(asset_id=aid, state=NO_RECORD, record=rec)

    local = getattr(asset, "local_path", "") or ""
    file_sha = known_sha if known_sha is not None else compute_sha256(local)
    v.file_sha256 = file_sha or ""

    if rec is None:
        v.reasons.append(
            "没有授权记录（payload.authorization 缺失）：无法把授权与这份文件对应起来")
        return v

    if not rec.sha256:
        v.state = UNBOUND_RECORD
        v.reasons.append(
            "授权记录未记录素材哈希：历史遗留记录，不能据此认为『当前文件已获授权』")
        return v
    v.record_sha256 = rec.sha256

    if not file_sha:
        v.state = HASH_UNAVAILABLE
        v.reasons.append(
            f"素材文件不可读（local_path={local or '(空)'}），无法校验授权绑定")
        return v

    if file_sha != rec.sha256:
        v.state = HASH_MISMATCH
        v.reasons.append(
            f"文件哈希与授权记录不一致：记录 {rec.sha256[:16]}… vs 当前 "
            f"{file_sha[:16]}…（文件已在授权后被替换或修改）")
        return v

    v.state = BOUND_OK
    if not rec.traceable:
        v.reasons.append(
            "绑定一致，但授权记录缺少可追溯字段（evidence_ref/authorized_at）")
    return v


__all__ = [
    "BOUND_OK", "HASH_MISMATCH", "NO_RECORD", "UNBOUND_RECORD",
    "HASH_UNAVAILABLE", "TRUSTED_STATES", "REQUIRED_FIELDS",
    "AuthorizationRecord", "BindingVerdict",
    "compute_sha256", "load_record", "verify_binding",
]
