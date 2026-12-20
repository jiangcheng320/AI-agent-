"""Pure validation and scoring for collected heat, rank and time metrics."""
import math
from datetime import datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8))


def valid_heat(value):
    if type(value) not in (int, float, str):
        return None
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def valid_rank(value):
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        try:
            n = int(value.strip())
        except ValueError:
            return None
        return n if n > 0 else None
    return None


def heat_score(hot_value, rank, hot_max=None):
    value = valid_heat(hot_value)
    if value is not None:
        maximum = valid_heat(hot_max) or 1_000_000
        return min(1.0, math.log1p(value) / math.log1p(maximum)), [f"hot_value={value:.0f}"]
    r = valid_rank(rank)
    if r is not None:
        score = 0.0 if r > 50 else max(0.0, 1.0 - (r - 1) / 50.0)
        return score, [f"rank={r}"]
    return 0.0, ["无有效热度指标"]


def _parse_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if "T" not in value and " " not in value.strip():
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=SHANGHAI)
    except (ValueError, OverflowError):
        return None


def freshness_score(published_at, collected_at, now, stale_days):
    if type(stale_days) is not int or stale_days <= 0:
        raise ValueError("stale_days must be a positive integer")
    # Only absent publication time permits the collection-time fallback.
    if published_at is not None and published_at != "":
        basis, label = _parse_time(published_at), "发布于"
    elif collected_at is not None and collected_at != "":
        basis, label = _parse_time(collected_at), "采集于"
    else:
        return 0.5, ["采集时间缺失，中性给分"]
    if basis is None:
        return 0.0, ["时间字段无效"]
    if now.tzinfo is None:
        now = now.replace(tzinfo=SHANGHAI)
    try:
        age = (now - basis).total_seconds() / 86400.0
    except (ValueError, OverflowError):
        return 0.0, ["时间字段无效"]
    if age < 0:
        return 0.0, ["时间晚于判定时钟"]
    if age > stale_days:
        return 0.0, [f"超时效 {age:.1f} 天"]
    return max(0.0, 1.0 - age / stale_days), [f"{label} {age:.1f} 天前"]
