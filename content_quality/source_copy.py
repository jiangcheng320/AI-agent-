"""Compare drafts with collected news bodies; similarity is not copyright clearance."""
from difflib import SequenceMatcher


def news_body_matches(body, topic, *, normalize):
    """Return per-source comparisons, including exact long draft excerpts.

    Compare each body separately: concatenation can dilute a copied article.
    Only actual string bodies are compared, irrespective of source admission.
    A matching untrusted source is a copy-risk signal, never factual evidence.
    """
    draft = normalize(body)
    if not draft or not isinstance(topic, dict):
        return []
    candidates = [("news", topic.get("news"))]
    for field in ("merged_sources", "corroborating_sources"):
        entries = topic.get(field)
        if isinstance(entries, (list, tuple)):
            candidates.extend((f"{field}[{i}]", item) for i, item in enumerate(entries))
    seen = set()
    matches = []
    for key, item in candidates:
        if not isinstance(item, dict) or not isinstance(item.get("content"), str):
            continue
        raw = item["content"]
        source = normalize(raw)
        if not source or source in seen:
            continue
        seen.add(source)
        matches.append((key, raw, SequenceMatcher(None, draft, source).ratio(),
                        len(draft) >= 80 and draft in source))
    return matches
