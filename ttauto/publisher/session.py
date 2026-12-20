"""夹具会话接入：只读取测试夹具，不登录、不导出、不写默认会话路径。

本模块不打开浏览器，不访问 mp.toutiao.com，不复制现网 Cookie / 会话。
夹具必须带显式标记；未标记的会话文件一律拒绝加载，以免误接入现网登录态。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Union

FIXTURE_KIND = "ttauto_session_fixture"
DEFAULT_SESSION_NAME = "toutiao_session.json"

# 副本与生产的默认会话路径：本模块绝不可写入。
ISOLATE_ROOT = Path(r"C:\Users\zzj\AppData\Local\Temp\p1s2_s2_br")
PROD_ROOT = Path(r"D:\程序\2026-10-11-18-52-41")
DEFAULT_FORBIDDEN_SESSION_PATHS = (
    ISOLATE_ROOT / "data" / DEFAULT_SESSION_NAME,
    PROD_ROOT / "data" / DEFAULT_SESSION_NAME,
)


class SessionFixtureError(Exception):
    """夹具会话无法使用（缺标记、路径非法、或试图写入默认会话位置）。"""


def default_session_path(project_dir: Union[str, Path]) -> Path:
    return Path(project_dir) / "data" / DEFAULT_SESSION_NAME


def _norm(path: Union[str, Path]) -> str:
    return str(Path(path)).replace("/", "\\").rstrip("\\").lower()


def is_forbidden_default_session_path(path: Union[str, Path]) -> bool:
    """是否为隔离副本或生产目录下的默认 ``data\\toutiao_session.json``。"""
    target = _norm(path)
    try:
        resolved = _norm(Path(path).resolve())
    except OSError:
        resolved = target
    for forbidden in DEFAULT_FORBIDDEN_SESSION_PATHS:
        cand = _norm(forbidden)
        try:
            cand_res = _norm(forbidden.resolve())
        except OSError:
            cand_res = cand
        if target == cand or resolved == cand or target == cand_res or resolved == cand_res:
            return True
    return False


def assert_not_default_session_path(path: Union[str, Path], *, action: str) -> Path:
    p = Path(path)
    if is_forbidden_default_session_path(p):
        raise SessionFixtureError(
            f"禁止{action}默认会话路径（隔离副本或生产 data\\\\{DEFAULT_SESSION_NAME}）：{p}"
        )
    # 也禁止往生产树任意位置写会话夹具
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    prod_mark = _norm(PROD_ROOT)
    if _norm(resolved).startswith(prod_mark) or _norm(p).startswith(prod_mark):
        raise SessionFixtureError(f"禁止{action}生产目录内的会话文件：{p}")
    return p


def is_fixture_session(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    kind = str(data.get("kind") or "").strip()
    return kind == FIXTURE_KIND and bool(data.get("fixture")) is True


def load_fixture_session(path: Union[str, Path]) -> Dict[str, Any]:
    """读取并校验夹具会话。不写盘、不联网。"""
    p = Path(path)
    if not p.is_file():
        raise SessionFixtureError(f"夹具会话文件不存在：{p}")
    try:
        text = p.read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SessionFixtureError(f"夹具会话不可解析：{p}（{exc}）") from exc
    if not is_fixture_session(data):
        raise SessionFixtureError(
            "拒绝加载未标记的会话文件：只允许 kind="
            f"{FIXTURE_KIND!r} 且 fixture=true 的测试夹具，"
            "以免误用现网 Cookie / 登录态"
        )
    return data


def write_fixture_session(
    path: Union[str, Path],
    *,
    account: str = "fixture-account",
    extra: Optional[Dict[str, Any]] = None,
) -> Path:
    """把合成夹具写到测试/临时目录。拒绝写入副本或生产的默认会话路径。"""
    p = assert_not_default_session_path(path, action="写入")
    payload: Dict[str, Any] = {
        "kind": FIXTURE_KIND,
        "fixture": True,
        "account": account,
        "cookies": [],
        "origins": [],
        "note": "synthetic fixture; not a live toutiao session",
    }
    if extra:
        # 不允许调用方把 fixture 标记抹掉
        merged = dict(extra)
        merged.pop("kind", None)
        merged.pop("fixture", None)
        payload.update(merged)
        payload["kind"] = FIXTURE_KIND
        payload["fixture"] = True
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def session_file_present(path: Union[str, Path]) -> bool:
    try:
        return Path(path).is_file()
    except OSError:
        return False


@dataclass(frozen=True)
class SessionPresence:
    path: str
    present: bool
    is_fixture: bool = False
    error: str = ""


def describe_session(path: Union[str, Path]) -> SessionPresence:
    """只读描述：文件是否存在、是否为夹具。不抛错，不写盘。"""
    p = Path(path)
    if not p.is_file():
        return SessionPresence(path=str(p), present=False)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return SessionPresence(path=str(p), present=True, is_fixture=False, error=str(exc))
    return SessionPresence(path=str(p), present=True, is_fixture=is_fixture_session(data))


def iter_forbidden_default_paths() -> Iterable[Path]:
    return DEFAULT_FORBIDDEN_SESSION_PATHS


__all__ = [
    "FIXTURE_KIND",
    "DEFAULT_SESSION_NAME",
    "DEFAULT_FORBIDDEN_SESSION_PATHS",
    "SessionFixtureError",
    "default_session_path",
    "is_forbidden_default_session_path",
    "assert_not_default_session_path",
    "is_fixture_session",
    "load_fixture_session",
    "write_fixture_session",
    "session_file_present",
    "SessionPresence",
    "describe_session",
    "iter_forbidden_default_paths",
]
