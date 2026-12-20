"""Read-only suggestions from explicitly classified, locally registered images."""
import hashlib
import json
import re
import unicodedata

from .payload_integrity import PayloadIntegrityError

MAX_ENTRIES = 1000
MAX_TAGS = 32
_FIELDS = ("asset_id", "trend_id", "source_url", "source_platform", "media_type",
           "local_path", "sha256", "download_status", "verification_status",
           "rights_status", "license_evidence", "usage_restrictions", "rights_holder",
           "license_type", "license_source", "license_document_path",
           "license_document_sha256", "license_valid_from", "license_valid_until",
           "license_territory", "allowed_uses", "attribution_required", "attribution_text",
           "portrait_rights_status")


def _token(value):
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError("invalid category or keyword")
    normalized = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if not normalized or len(normalized) > 80:
        raise ValueError("invalid category or keyword")
    return normalized


def _tags(values):
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_TAGS:
        raise ValueError("expected 1 to 32 explicit keywords")
    return sorted({_token(value) for value in values})


def _id(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 256:
        raise ValueError("invalid identity")
    return value


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _snapshot(record):
    # Bind the recorded license revision, not just current field values. A
    # change followed by a restoration must not resurrect a stale review.
    payload = getattr(record, "payload", {})
    if not isinstance(payload, dict):
        raise ValueError("invalid catalog record payload")
    history = payload.get("license_history", [])
    if not isinstance(history, list):
        raise ValueError("invalid catalog license history")
    snapshot = {"schema": "catalog-record-v2",
                "fields": {name: getattr(record, name, None) for name in _FIELDS},
                "created_at": getattr(record, "created_at", None),
                "license_history": history}
    return hashlib.sha256(json.dumps(snapshot,
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _eligible(record, policy, columns, day):
    if (record is None or getattr(record, "media_type", None) != "image"
            or getattr(record, "publish_candidate", False) is not True
            or getattr(record, "rights_status", None) not in ("licensed", "cc0", "public_domain")
            or getattr(record, "verification_status", None) != "VERIFIED"
            or not _sha(getattr(record, "sha256", None))
            or not _sha(getattr(record, "license_document_sha256", None))
            or getattr(record, "portrait_rights_status", None) not in ("cleared", "none_applicable")
            or not isinstance(getattr(record, "usage_restrictions", None), str)):
        return False
    return policy(record, columns=columns, today=day, require_commercial=True,
                  require_adaptation=True, verify_files=True).ok is True


def _policy_context(service):
    from content_quality.license_policy import structured_publish_candidate
    from ttauto.timeutil import today
    return structured_publish_candidate, service.registry.available_license_columns(), today(service.timezone)


def classify_image(service, asset_id, category, keywords, *, reviewed=False):
    """Build a catalog entry for explicit human-reviewed labels, not image recognition."""
    if reviewed is not True:
        raise ValueError("explicit label review required")
    aid, category, keywords = _id(asset_id), _token(category), _tags(keywords)
    record = service.registry.get(aid)
    if not _eligible(record, *_policy_context(service)) or record.asset_id != aid:
        raise ValueError("asset not eligible for catalog")
    return {"asset_id": aid, "record_sha256": _snapshot(record),
            "category": category, "keywords": keywords}


def search_images(service, entries, category, keywords, trend_id, *, limit=10):
    """Return recommendations only, with live local rights checks and snapshot binding.

    No registry writes or automatic cross-topic assignment. A match is lexical,
    not verified visual relevance, free acquisition, or permission to publish.
    A typed payload error from a single registry read rejects only that row.
    Other read or verifier exceptions abort rather than returning false success.
    """
    category, tags, trend_id = _token(category), set(_tags(keywords)), _id(trend_id)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("invalid result limit")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError("invalid catalog size")
    prepared, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"asset_id", "record_sha256", "category", "keywords"}:
            raise ValueError("invalid catalog entry")
        aid = _id(entry["asset_id"])
        if aid in seen or not _sha(entry["record_sha256"]):
            raise ValueError("duplicate asset or invalid record digest")
        seen.add(aid)
        cat, labels = _token(entry["category"]), set(_tags(entry["keywords"]))
        overlap = sorted(tags & labels)
        if cat == category and overlap:
            prepared.append((aid, entry["record_sha256"], overlap))
    policy, columns, day = _policy_context(service)
    results, rejected = [], []
    for aid, fingerprint, overlap in prepared:
        try:
            record = service.registry.get(aid)
        except PayloadIntegrityError:
            rejected.append({"asset_id": aid, "reason": "record_payload_invalid"})
            continue
        if record is None or record.asset_id != aid or _snapshot(record) != fingerprint:
            rejected.append({"asset_id": aid, "reason": "record_missing_or_changed"})
            continue
        if not _eligible(record, policy, columns, day):
            rejected.append({"asset_id": aid, "reason": "local_eligibility_failed"})
            continue
        same_topic = record.trend_id == trend_id
        results.append({"asset_id": aid, "matched_keywords": overlap,
                        "match_count": len(overlap), "same_topic": same_topic,
                        "cross_topic_review_required": not same_topic})
    results.sort(key=lambda item: (not item["same_topic"], -item["match_count"], item["asset_id"]))
    return {"schema": "image-catalog-search-v1", "matched_count": len(results),
            "candidates": results[:limit], "rejected": rejected, "publish_authorized": False,
            "source_authenticity_verified": False, "visual_relevance_verified": False,
            "zero_acquisition_price_verified": False}
