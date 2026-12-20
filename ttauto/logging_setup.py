"""统一日志配置。

所有模块通过 ``logging.getLogger("ttauto.<module>")`` 获取 logger，
CLI 在启动时调用一次 :func:`setup_logging`。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Optional

from .paths import LOGS_DIR, ensure_dir

LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-28s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_configured = False


def setup_logging(
    level: str | int = "INFO",
    log_dir: Optional[Path] = None,
    *,
    to_file: bool = True,
    force: bool = False,
) -> logging.Logger:
    """配置根 logger，返回 ttauto logger。

    重复调用是幂等的（force=True 可强制重配）。
    """
    global _configured
    root = logging.getLogger("ttauto")

    if _configured and not force:
        return root

    if isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)

    root.handlers.clear()
    root.setLevel(level)
    root.propagate = False

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    stream = logging.StreamHandler(stream=sys.stdout)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    if to_file:
        target = log_dir or LOGS_DIR
        ensure_dir(target)
        from .timeutil import now

        logfile = target / f"ttauto-{now().strftime('%Y-%m-%d')}.log"
        fh = logging.FileHandler(logfile, encoding="utf-8")
        fh.setFormatter(formatter)
        root.addHandler(fh)

    _configured = True
    return root
