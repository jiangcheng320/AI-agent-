"""Deterministic ordering of already eligible legacy draft candidates."""
from datetime import datetime, timezone, timedelta

PREFERRED = {"sports": 0, "travel": 1, "lifestyle": 2, "food": 3, "entertainment": 4}


def _published_time(value):
    """Return an aware UTC timestamp; reject missing or malformed dates."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if "T" not in value and " " not in value.strip():
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        return dt.astimezone(timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def order_eligible(rows):
    """Keep legacy category/scene/body priorities; compare time as an instant.

    This is only soft ranking. It cannot create an eligibility decision.
    Unknown or malformed timestamps rank last within the same priority group.
    """
    def key(row):
        category = str(row.get("d061_category") or "").strip().lower()
        scene = str(row.get("d061_scene") or "").strip().lower()
        body_len = row.get("body_len")
        if type(body_len) is not int or body_len < 0:
            body_len = 0
        published = _published_time(row.get("published_at"))
        return (PREFERRED.get(category, 9), int(scene in ("", "generic")),
                -body_len, published is None, -published if published is not None else 0,
                str(row.get("task_id") or ""))

    return sorted((row for row in rows if row.get("eligible") is True), key=key)


def rank_reviewed_candidates(rows, topics_by_id, ranker, *, now):
    """Score only already eligible topics; fail closed on inconsistent results.

    The shared score comes first across all eligible categories and scenes.
    Equal scores keep legacy category/scene/body/time/ID priorities. The score is
    a cold-start heuristic, not an earnings forecast or permission to publish.
    """
    import math

    ordered = order_eligible(rows)
    if not ordered:
        return []
    ids = [row.get("task_id") for row in ordered]
    if any(not isinstance(key, str) or not key for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid or duplicate eligible task ID")
    topics = []
    for key in ids:
        topic = topics_by_id.get(key)
        if not isinstance(topic, dict) or topic.get("task_id") != key:
            raise ValueError("missing or mismatched eligible topic")
        topics.append(topic)
    scores = {}
    for result in ranker(topics, now=now):
        key, score = result.task_id, result.score
        if key not in ids or key in scores:
            raise ValueError("unexpected or duplicate scored task ID")
        if type(score) not in (float, int) or not math.isfinite(score) or not 0 <= score <= 1 + 1e-9:
            raise ValueError("invalid topic score")
        scores[key] = (min(1.0, score), result.to_dict())
    if set(scores) != set(ids):
        raise ValueError("incomplete topic scoring")
    enriched = []
    for row in ordered:
        score, detail = scores[row["task_id"]]
        enriched.append(dict(row, topic_score=score, topic_score_detail=detail))

    def group_key(row):
        category = str(row.get("d061_category") or "").strip().lower()
        scene = str(row.get("d061_scene") or "").strip().lower()
        return -row["topic_score"], PREFERRED.get(category, 9), int(scene in ("", "generic"))

    return sorted(enriched, key=group_key)


RANKING_SCOPE = "shared_score_across_eligible_domains_legacy_ties_not_profit_prediction"


def validate_candidate_pack(pack, *, now):
    """Validate a fresh picker snapshot before any costly orchestration.

    This is an input consistency check, not a substitute for live task review.
    A snapshot is admitted only within 15 minutes of its recorded picker clock.
    """
    if not isinstance(pack, dict) or pack.get("ranking_policy") != "v2-012" or pack.get("ranking_scope") != RANKING_SCOPE:
        raise ValueError("incompatible candidate snapshot")
    clock = pack.get("clock")
    if not isinstance(clock, str) or "T" not in clock:
        raise ValueError("invalid candidate snapshot clock")
    try:
        stamp = datetime.fromisoformat(clock)
        if stamp.utcoffset() is None or now.utcoffset() is None:
            raise ValueError("timezone required")
        age = now.astimezone(timezone.utc) - stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError, TypeError, AttributeError) as exc:
        raise ValueError("invalid candidate snapshot clock") from exc
    if not timedelta(0) <= age <= timedelta(minutes=15):
        raise ValueError("stale or future candidate snapshot")
    rows = pack.get("candidates")
    excluded = pack.get("excluded")
    total, eligible = pack.get("total"), pack.get("eligible")
    if (not isinstance(rows, list) or not isinstance(excluded, list)
            or type(total) is not int or type(eligible) is not int
            or eligible != len(rows) or total != len(rows) + len(excluded) or total > 2000):
        raise ValueError("inconsistent candidate snapshot counts")
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("eligible") is not True:
            raise ValueError("candidate not eligible")
        key = row.get("task_id")
        if not isinstance(key, str) or not key or key != key.strip() or key in ids:
            raise ValueError("invalid or duplicate candidate task ID")
        if row.get("status") not in ("COLLECTED", "SELECTED"):
            raise ValueError("candidate snapshot status not selectable")
        ids.add(key)
    for row in excluded:
        if not isinstance(row, dict) or row.get("eligible") is True:
            raise ValueError("invalid excluded candidate")
        key = row.get("task_id")
        if not isinstance(key, str) or not key or key != key.strip() or key in ids:
            raise ValueError("invalid or duplicate candidate task ID")
        ids.add(key)
    return rows
