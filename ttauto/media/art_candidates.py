"""Conservative image selection before transformation or publication binding."""


def authorized_images(candidates, check):
    """Keep only identified images passing the supplied full license check.

    Exceptions are propagated; a broken verifier is not an empty catalog.
    The check is a local eligibility assessment, not proof of ownership.
    """
    kept = []
    seen = set()
    for asset in candidates:
        aid = getattr(asset, "asset_id", None)
        if not isinstance(aid, str) or not aid.strip() or aid in seen:
            continue
        if getattr(asset, "media_type", None) != "image":
            continue
        if getattr(asset, "publish_candidate", False) is not True:
            continue
        if check(asset).ok is not True:
            continue
        kept.append(asset)
        seen.add(aid)
    return kept


def selected_ai_image(candidates, asset_id):
    """A generator result cannot introduce an ID outside reviewed candidates."""
    if not isinstance(asset_id, str) or not asset_id.strip():
        return []
    return [asset for asset in candidates if asset.asset_id == asset_id]


def recheck_registered_images(candidates, registry, trend_id, check):
    """Reject stale or foreign candidate snapshots before any image processing."""
    import json

    def snapshot(asset):
        return json.dumps(asset.to_dict(), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)

    current_images = []
    for asset in candidates:
        aid = getattr(asset, "asset_id", None)
        if not isinstance(aid, str) or not aid.strip():
            continue
        if getattr(asset, "media_type", None) != "image":
            continue
        if getattr(asset, "publish_candidate", False) is not True:
            continue
        if registry is None:
            raise ValueError("material registry unavailable")
        current = registry.get(aid)
        if (current is None or current.asset_id != aid
                or current.trend_id != trend_id
                or snapshot(current) != snapshot(asset)):
            raise ValueError("material candidate changed; refresh readiness")
        current_images.append(current)
    return authorized_images(current_images, check)
