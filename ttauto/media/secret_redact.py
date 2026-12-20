"""D-053 第 4 项：密钥脱敏（素材记录、provenance、日志、异常原因写出前统一过一遍）。

覆盖：
* 当前进程环境里的图像/LLM 密钥原文（只在内存里比对，不复制到新变量之外的任何地方）；
* ``Bearer <token>``（含引号、``%20``）；
* ``key=…`` / ``key: …`` 以及 JSON / Python 字面量里带引号的写法
  （``"api_key": "…"``、``'Authorization': 'Bearer …'``、转义的 ``\\"api_key\\": \\"…\\"``）；
* 不在环境变量里、但形似方舟 API Key 的串：新格式 ``ark-…``（含数字、≥16 位）
  与历史 UUID 格式 ``xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx``；以及 ``sk-…``。

本仓库自己的 asset_id / task_id / sha256 都是不带连字符的十六进制，不会被 UUID 规则误伤。
"""
from __future__ import annotations

import os
import re
from typing import Any

REDACTED = "[REDACTED]"
KEY_ENV_NAMES = ("TTAUTO_IMAGE_API_KEY", "TTAUTO_LLM_API_KEY", "ARK_API_KEY")

_KEY_NAMES = (
    r"(?:x[_-]?api[_-]?key|ark[_-]?api[_-]?key|api[_-]?key|apikey|authorization"
    r"|access[_-]?key|secret[_-]?key|access[_-]?token|secret|token|password)"
)
#: 键名（可带引号/转义引号）+ 分隔符 + 可选引号 + 值（可带 Bearer 前缀）
_KEYED_RE = re.compile(
    r"(?i)(\\?[\"']?" + _KEY_NAMES + r"\\?[\"']?\s*[:=]\s*\\?[\"']?)"
    r"((?:bearer(?:\s+|%20))?[^\s\"'\\,;}\])]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)(\s+|%20)\\?[\"']?[^\s\"'\\,;}\])]+")
_ARK_KEY_RE = re.compile(r"(?i)(?<![0-9a-z])ark-(?=[0-9a-z_\-]*\d)[0-9a-z][0-9a-z_\-]{15,}")
_UUID_RE = re.compile(
    r"(?i)(?<![0-9a-z])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-z])")
_SK_RE = re.compile(r"(?<![0-9A-Za-z])sk-[A-Za-z0-9_\-]{16,}")


def redact_secrets(text: Any) -> str:
    """返回脱敏后的字符串（不截断）。"""
    out = "" if text is None else str(text)
    if not out:
        return out
    for name in KEY_ENV_NAMES:
        val = str(os.environ.get(name) or "").strip()
        if val and len(val) >= 6 and val in out:
            out = out.replace(val, REDACTED)
    out = _KEYED_RE.sub(lambda m: m.group(1) + REDACTED, out)
    out = _BEARER_RE.sub(lambda m: m.group(1) + " " + REDACTED, out)
    out = _ARK_KEY_RE.sub(REDACTED, out)
    out = _UUID_RE.sub(REDACTED, out)
    out = _SK_RE.sub(REDACTED, out)
    return out


def redact_obj(obj: Any) -> Any:
    """递归脱敏 dict / list / tuple 里的字符串值（键名不改；非字符串原样返回）。"""
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(v) for v in obj)
    return obj


__all__ = ["REDACTED", "KEY_ENV_NAMES", "redact_secrets", "redact_obj"]
