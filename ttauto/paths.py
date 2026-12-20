"""项目路径常量。

统一在这里解析，业务模块不再自己拼路径，保证 Windows / POSIX 兼容。
"""
from __future__ import annotations

from pathlib import Path

# ttauto/paths.py -> ttauto/ -> 项目根
PROJECT_ROOT: Path = Path(__file__).resolve().parents[1]

DATA_DIR: Path = PROJECT_ROOT / "data"
LOGS_DIR: Path = PROJECT_ROOT / "logs"
REPORTS_DIR: Path = PROJECT_ROOT / "reports"
MEDIA_DIR: Path = PROJECT_ROOT / "data" / "media"
CONFIG_FILE: Path = PROJECT_ROOT / "config.yaml"
ENV_FILE: Path = PROJECT_ROOT / ".env"


def ensure_dir(path: Path) -> Path:
    """创建目录（幂等），返回同一路径。"""
    path.mkdir(parents=True, exist_ok=True)
    return path


def resolve_project_path(value: str | Path) -> Path:
    """把配置里的相对路径解析为相对项目根的绝对路径。"""
    p = Path(value)
    return p if p.is_absolute() else (PROJECT_ROOT / p)
