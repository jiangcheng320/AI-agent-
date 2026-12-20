"""Resolve explicitly reviewed video clips from the local license registry."""
import hashlib
import json
from pathlib import Path
import re


def bind_video_clips(registry, asset_ids, trend_id, *, timezone, reviewed=False):
    """Return ordered local clip identities; never grant publication permission.

    Call again before export. Requires a trusted, stationary local registry/filesystem.
    Until credit rendering is supported, only accept no-credit/no-restriction records.
    """
    from content_quality.license_policy import LICENSE_FIELDS, structured_publish_candidate
    from ttauto.timeutil import today
    if reviewed is not True or registry is None:
        raise ValueError("explicit clip review and registry required")
    if not isinstance(trend_id, str) or not trend_id.strip():
        raise ValueError("clip topic required")
    if (not isinstance(asset_ids, (list, tuple)) or not 1 <= len(asset_ids) <= 20
            or any(not isinstance(a, str) or not a.strip() for a in asset_ids)
            or len(set(asset_ids)) != len(asset_ids)):
        raise ValueError("invalid or duplicate clip identities")
    columns = registry.available_license_columns()
    if columns is None:
        raise ValueError("clip license ledger unavailable")
    day = today(timezone)
    bindings = []
    for aid in asset_ids:
        record = registry.get(aid)
        if (record is None or record.asset_id != aid or record.trend_id != trend_id
                or record.media_type != "video" or record.publish_candidate is not True
                or record.verification_status != "VERIFIED"):
            raise ValueError("clip identity, topic or verification failed")
        if (record.portrait_rights_status not in ("cleared", "none_applicable")
                or type(record.attribution_required) not in (int, str)
                or record.attribution_required not in (0, "0")
                or record.usage_restrictions != ""):
            raise ValueError("clip portrait, credit or restriction review required")
        if (not isinstance(record.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", record.sha256)
                or not isinstance(record.source_url, str) or not record.source_url.strip()
                or not isinstance(record.local_path, str) or not record.local_path):
            raise ValueError("clip source or hash missing")
        path = Path(record.local_path)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError("verified absolute local clip path required")
        verdict = structured_publish_candidate(record, columns=columns, today=day,
                                               require_commercial=True, require_adaptation=True, verify_files=True)
        if verdict.ok is not True:
            raise ValueError("clip license refused: " + "; ".join(verdict.codes))
        fields = {name: getattr(record, name, None) for name in LICENSE_FIELDS}
        fields.update({name: getattr(record, name, None) for name in ("source_url", "rights_status", "license_evidence", "usage_restrictions", "local_path", "sha256", "trend_id")})
        fingerprint = hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()
        bindings.append({"asset_id": aid, "trend_id": trend_id, "path": str(path.resolve()),
                         "sha256": record.sha256, "license_snapshot_sha256": fingerprint})
    return bindings
