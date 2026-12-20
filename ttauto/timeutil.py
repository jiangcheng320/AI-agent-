"""时间工具。

时间戳约定（全项目统一，见 DECISIONS.md D-007）：
    - 数据库中的所有时间字段一律为 ISO 8601 字符串，带显式时区偏移，
      例如 ``2026-10-11T19:20:38+08:00``。
    - 默认时区取自配置 ``app.timezone``（默认 Asia/Shanghai）。
    - 比较时间时先解析为 aware datetime，不做“本地时间”隐式假设。
"""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "Asia/Shanghai"
_FALLBACK = timezone(timedelta(hours=8), name="UTC+08:00")


def get_tz(tz_name: str | None = None):
    """返回 tzinfo；无法识别时退化为 UTC+8 并保持可用。"""
    name = tz_name or DEFAULT_TZ
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return _FALLBACK


def now(tz_name: str | None = None) -> datetime:
    """当前时间（带时区）。"""
    return datetime.now(get_tz(tz_name))


def now_iso(tz_name: str | None = None) -> str:
    """当前时间的 ISO 8601 字符串（带偏移）。"""
    return to_iso(now(tz_name))


def today(tz_name: str | None = None) -> date:
    """当前当地日期，与 :func:`now` / :func:`now_iso` 使用同一套时钟。

    授权期限等按日判断必须走这里，不得再把 ``date.today()`` 当成第二套日期源。
    在 Windows 上设置 ``TZ=Asia/Shanghai`` 时，``date.today()`` 可能落到 UTC 日。
    """
    stamp = now_iso(tz_name)
    return date.fromisoformat(stamp[:10])


def to_iso(dt: datetime) -> str:
    """保证带时区后输出 ISO 8601。naive 时间按默认时区处理。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_tz())
    return dt.isoformat(timespec="seconds")


def now_iso_us(tz_name: str | None = None) -> str:
    """微秒精度的 ISO 8601 时间戳（V4.2-A）。

    为什么需要：``official_evidence`` 用 ``checked_at`` 决定"哪一条结论最新"。
    秒级精度下，同一次运行里"标记作废"和"重新核实通过"很容易落在同一秒，
    ``max(checked_at)`` 就分不出先后 —— 那会让"作废"与"通过"互相压不住。
    微秒精度让顺序有唯一解，且仍是可直接比较的字符串（ISO 字典序 = 时间序）。
    """
    return now(tz_name).isoformat(timespec="microseconds")


def to_iso_us(dt: datetime) -> str:
    """把 datetime 规范成微秒精度 ISO 8601（与 :func:`now_iso_us` 同格式）。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_tz())
    return dt.isoformat(timespec="microseconds")


def parse_iso(value: str) -> datetime:
    """解析 ISO 8601；naive 时间补默认时区。"""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_tz())
    return dt
