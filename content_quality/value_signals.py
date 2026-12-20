"""Conservative lexical value indicators, not semantic or commercial evaluation."""
import re
import unicodedata

_SENTENCES = re.compile(r"[。｡！？；\n\r\x85\u2028\u2029!?;]+|[.．](?=\s|$)")


def value_score(body, minimum, weight, *, filler_phrases, existing_filler_count, has_heat):
    """Discount empty formatting, normalized repeated sentences and known filler.

    Preserve the previous missing-heat penalty and never raise its legacy score.
    This does not verify facts, originality, reader interest or revenue.
    """
    seen = {}
    total = 0
    for part in _SENTENCES.split(body):
        key = "".join(ch.lower() for ch in part if ch.isalnum())
        if not key:
            continue
        total += len(key)
        # Normalize identity only, not character credit: compatibility expansion
        # must not inflate length. Use the shortest original variant regardless
        # of order, so this refinement cannot increase the previous score.
        canonical = unicodedata.normalize("NFKC", key).casefold()
        seen[canonical] = min(seen.get(canonical, len(key)), len(key))
    unique = sum(seen.values())
    effective = min(len(body), unique)
    diversity = unique / total if total else 0.0
    length_factor = min(1.0, effective / max(1, minimum)) if minimum else 1.0
    occurrences = sum(body.count(phrase) for phrase in set(filler_phrases) if phrase)
    filler_count = max(existing_filler_count, occurrences)
    score = weight * length_factor * diversity - min(4.0, filler_count * 1.5)
    legacy = weight * (min(1.0, len(body) / max(1, minimum)) if minimum else 1.0)
    legacy -= min(4.0, existing_filler_count * 1.5)
    if not has_heat:
        score -= 1.0
        legacy -= 1.0
    return {"score": max(0.0, min(score, legacy)), "raw_chars": len(body),
            "effective_chars": effective, "normalized_chars": total,
            "duplicate_chars": total - unique, "filler_occurrences": occurrences,
            "filler_count_for_penalty": filler_count, "diversity": diversity}
