"""Import explicitly reviewed, zero-acquisition-price local image declarations."""
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

LICENSE_KEYS = frozenset({"rights_holder", "license_type", "license_source",
    "license_valid_from", "license_valid_until", "license_territory", "allowed_uses",
    "attribution_required", "attribution_text", "portrait_rights_status"})
ENTRY_KEYS = frozenset({"image_file", "image_sha256", "license_file", "license_sha256",
    "source_url", "source_platform", "trend_id", "rights_status", "license_evidence",
    "usage_restrictions", "acquisition_cost_fen", "license"})


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _read(root, name, digest, limit):
    if not _text(name) or name in (".", "..") or any(c in name for c in "/\\:"):
        raise ValueError("expected a simple local filename")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("expected lowercase SHA256")
    path = root / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("local file unavailable")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit or sha256(data).hexdigest() != digest:
        raise ValueError("local file size or digest mismatch")
    return path, data


def _directory(path):
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("existing trusted directory required")
    return path.resolve()


def import_free_image(service, source_dir, evidence_dir, entry, *, reviewed=False):
    """Register one reviewed local image through the existing MediaService.

    The caller must check actual rights and zero acquisition price independently.
    No download, model call, permission upgrade, or publication is performed.
    Failed imports may leave an unreferenced evidence object or media file.
    """
    if reviewed is not True:
        raise ValueError("explicit review of acquisition and rights required")
    if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
        raise ValueError("invalid local image declaration fields")
    if type(entry["acquisition_cost_fen"]) is not int or entry["acquisition_cost_fen"] != 0:
        raise ValueError("zero acquisition price must be explicitly declared")
    for key in ("source_url", "source_platform", "trend_id", "license_evidence"):
        if not _text(entry[key]):
            raise ValueError("missing source, topic or license evidence")
    url = urlsplit(entry["source_url"])
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("HTTPS source reference required")
    if entry["rights_status"] not in ("licensed", "public_domain", "cc0"):
        raise ValueError("explicit third-party license required")
    if not isinstance(entry["usage_restrictions"], str):
        raise ValueError("invalid usage restrictions")
    license_fields = entry["license"]
    if not isinstance(license_fields, dict) or set(license_fields) != LICENSE_KEYS:
        raise ValueError("incomplete license declaration")
    for key in LICENSE_KEYS - {"attribution_required", "allowed_uses", "attribution_text", "license_valid_from"}:
        if not _text(license_fields[key]):
            raise ValueError("missing license field: " + key)
    if license_fields["license_valid_from"] is not None and not _text(license_fields["license_valid_from"]):
        raise ValueError("invalid license start")
    if type(license_fields["attribution_required"]) is not int or license_fields["attribution_required"] not in (0, 1):
        raise ValueError("explicit attribution flag required")
    if not isinstance(license_fields["attribution_text"], str) or (license_fields["attribution_required"] and not license_fields["attribution_text"].strip()):
        raise ValueError("missing attribution")
    uses = license_fields["allowed_uses"]
    if not isinstance(uses, list) or not uses or not all(_text(x) for x in uses):
        raise ValueError("explicit allowed uses required")
    if license_fields["portrait_rights_status"] not in ("cleared", "none_applicable"):
        raise ValueError("portrait rights unresolved")
    root, evidence = _directory(source_dir), _directory(evidence_dir)
    if root == evidence:
        raise ValueError("evidence directory must be separate")
    limit = service.max_file_size_mb
    if type(limit) is not int or limit <= 0:
        raise ValueError("invalid media size limit")
    image, raw = _read(root, entry["image_file"], entry["image_sha256"], min(limit, 50) * 1024 * 1024)
    doc, doc_bytes = _read(root, entry["license_file"], entry["license_sha256"], 5 * 1024 * 1024)
    if image == doc or entry["image_sha256"] == entry["license_sha256"]:
        raise ValueError("license evidence must be distinct from image")
    from .verify import verify_bytes
    from content_quality.license_policy import structured_publish_candidate
    from ttauto.timeutil import today
    check = verify_bytes(raw, filename=image.name, declared_kind="image",
                         allowed_kinds=("image",), max_size_mb=limit, timezone=service.timezone)
    if check.ok is not True or check.status != "VERIFIED" or check.sha256 != entry["image_sha256"]:
        raise ValueError("image validation failed")
    columns = service.registry.available_license_columns()
    checked_on = today(service.timezone)
    fields = dict(license_fields, allowed_uses=json.dumps(uses, ensure_ascii=False),
                  license_document_path=str(doc), license_document_sha256=entry["license_sha256"])
    metadata = {key: entry[key] for key in ("source_url", "source_platform", "trend_id", "rights_status", "license_evidence", "usage_restrictions")}
    projection = dict(metadata, **fields, asset_id="preflight", media_type="image",
                      local_path=str(image), sha256=check.sha256, download_status="DOWNLOADED",
                      verification_status=check.status)
    def require_policy(asset):
        verdict = structured_publish_candidate(asset, columns=columns, today=checked_on,
                                               require_commercial=True, require_adaptation=True, verify_files=True)
        if verdict.ok is not True:
            raise ValueError("structured license review refused: " + "; ".join(verdict.codes))
    require_policy(projection)
    target = evidence / entry["license_sha256"]
    fields["license_document_path"] = str(target)
    expected = dict(metadata, **fields, media_type="image", sha256=check.sha256)
    def verify_record(record):
        if any(getattr(record, key, None) != value for key, value in expected.items()):
            raise ValueError("existing asset identity or license conflicts")
        if record.publish_candidate is not True:
            raise ValueError("registered asset is not a candidate")
        require_policy(record)
    existing = service.registry.find_existing(source_url=metadata["source_url"],
        trend_id=metadata["trend_id"], media_type="image", sha256=check.sha256)
    if existing is not None:
        verify_record(existing)
        return {"asset_id": existing.asset_id, "created": False, "declared_acquisition_cost_fen": 0,
                "source_authenticity_verified": False, "publish_authorized": False}
    try:
        with target.open("xb") as stream:
            stream.write(doc_bytes)
    except FileExistsError:
        pass
    _read(evidence, target.name, entry["license_sha256"], 5 * 1024 * 1024)
    result = service.import_asset(**metadata, **fields, media_type="image", data=raw, filename=image.name)
    verify_record(result.record)
    return {"asset_id": result.record.asset_id, "created": result.created,
            "declared_acquisition_cost_fen": 0, "source_authenticity_verified": False,
            "publish_authorized": False}
