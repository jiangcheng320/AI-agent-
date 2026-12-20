"""热点去重策略。

跨数据源去重：不同平台对同一热点的标题可能完全相同（例如抖音热榜与头条热榜
同源于同一事件），因此以**归一化标题**的哈希作为 ``dedup_key``，
使不同来源的同一热点合并为一条任务。

归一化规则：
    1. 去除首尾空白
    2. 只保留字母 / 数字 / 中日韩文字（去掉空格、标点、#、emoji 等）
    3. 英文统一小写
"""
from __future__ import annotations

import hashlib
import re

_WHITESPACE = re.compile(r"\s+")
DEDUP_PREFIX = "t:"


def normalize_title(title: str) -> str:
    """返回用于去重的归一化标题。"""
    if not title:
        return ""
    text = _WHITESPACE.sub("", str(title)).strip()
    kept = [ch for ch in text if ch.isalnum()]
    normalized = "".join(kept).lower()
    return normalized or text.lower()


def make_dedup_key(title: str, *, prefix: str = DEDUP_PREFIX) -> str:
    """基于归一化标题生成稳定的去重键。"""
    normalized = normalize_title(title)
    if not normalized:
        raise ValueError("标题为空，无法生成 dedup_key")
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()
    return f"{prefix}{digest[:40]}"


def make_media_dedup_key(file_hash: str, *, prefix: str = "m:") -> str:
    """素材去重键（按文件哈希），阶段 3 使用。"""
    return f"{prefix}{str(file_hash).strip().lower()}"


__all__ = ["normalize_title", "make_dedup_key", "make_media_dedup_key", "DEDUP_PREFIX"]
