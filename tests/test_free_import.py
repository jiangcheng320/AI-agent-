"""Local free image import with actual image, registry and structured policy."""
import hashlib
import io

from PIL import Image
import pytest

from ttauto.media.free_import import import_free_image


def test_local_reviewed_image_registration(media_service, tmp_path):
    source, evidence = tmp_path / "free-source", tmp_path / "free-evidence"
    source.mkdir()
    evidence.mkdir()
    buf = io.BytesIO()
    Image.new("RGB", (640, 400), (80, 140, 200)).save(buf, format="PNG")
    raw = buf.getvalue()
    doc = b"Synthetic test license, not actual rights evidence"
    (source / "photo.png").write_bytes(raw)
    (source / "license.txt").write_bytes(doc)
    entry = {
        "image_file": "photo.png", "image_sha256": hashlib.sha256(raw).hexdigest(),
        "license_file": "license.txt", "license_sha256": hashlib.sha256(doc).hexdigest(),
        "source_url": "https://example.invalid/photo", "source_platform": "synthetic-test",
        "trend_id": "local-free-topic", "rights_status": "licensed", "license_evidence": "synthetic test only",
        "usage_restrictions": "", "acquisition_cost_fen": 0,
        "license": {
            "rights_holder": "synthetic tester", "license_type": "cc_by",
            "license_source": "platform_terms", "license_valid_from": None,
            "license_valid_until": "perpetual", "license_territory": "worldwide",
            "allowed_uses": ["editorial", "commercial", "adapt"],
            "attribution_required": 1, "attribution_text": "synthetic credit",
            "portrait_rights_status": "none_applicable",
        },
    }
    with pytest.raises(ValueError, match="explicit review"):
        import_free_image(media_service, source, evidence, entry)
    result = import_free_image(media_service, source, evidence, entry, reviewed=True)
    assert result["created"] is True
    assert result["publish_authorized"] is False
    record = media_service.registry.get(result["asset_id"])
    assert record.trend_id == entry["trend_id"]
    assert record.license_document_sha256 == entry["license_sha256"]
    assert record.attribution_text == "synthetic credit"
    assert not import_free_image(media_service, source, evidence, entry, reviewed=True)["created"]
    with pytest.raises(ValueError, match="conflicts"):
        import_free_image(media_service, source, evidence, dict(entry, trend_id="other"), reviewed=True)

    # Catalog integration: existing binding stays intact; rights files are rechecked.
    from ttauto.media.catalog import classify_image, search_images
    label = classify_image(media_service, result["asset_id"], "测试", ["合成图片"], reviewed=True)
    same = search_images(media_service, [label], "测试", ["合成图片"], entry["trend_id"])
    assert same["candidates"][0]["same_topic"] is True
    other = search_images(media_service, [label], "测试", ["合成图片"], "other")
    assert other["candidates"][0]["cross_topic_review_required"] is True
    assert not other["publish_authorized"]
    assert media_service.registry.get(result["asset_id"]).trend_id == entry["trend_id"]
    (evidence / entry["license_sha256"]).write_bytes(b"tampered evidence")
    rejected = search_images(media_service, [label], "测试", ["合成图片"], entry["trend_id"])
    assert rejected["candidates"] == []
    assert rejected["rejected"][0]["reason"] == "local_eligibility_failed"
