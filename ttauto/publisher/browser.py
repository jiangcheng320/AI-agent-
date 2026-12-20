"""浏览器自动化发布骨架：失败关闭，本轮不得打开真实驱动。

负责人已决定后续走浏览器自动化（无可接官方发布 API）。本模块只提供：

    * 用夹具会话做接入（不登录、不导出会话、不触发短信）；
    * 在 ``dry_run`` 下记录发布意图；
    * 未获批真实驱动时，任何会打开浏览器、访问 mp.toutiao.com 或外发的入口一律拒绝。

不得在本模块 import / 启动 Playwright、Chrome 或访问真实页面。
真实驱动开工须另获批准，本轮 ``REAL_BROWSER_DRIVER_APPROVED`` 恒为 False。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from .session import load_fixture_session

# 本轮未获批开工真实浏览器驱动。测试里即便传入 approved=True，
# 也没有可执行的驱动实现，launch / navigate / publish 仍然失败关闭。
REAL_BROWSER_DRIVER_APPROVED = False


class BrowserAutomationError(Exception):
    """浏览器自动化骨架错误。"""


class BrowserDriverNotApprovedError(BrowserAutomationError):
    """真实驱动未获批或尚未实现，禁止打开浏览器或发网。"""


@dataclass
class BrowserPublishSkeleton:
    """失败关闭的浏览器发布骨架。"""

    dry_run: bool = True
    approved: bool = False
    session_path: Optional[str] = None
    session: Optional[Dict[str, Any]] = field(default=None, init=False)
    intents: List[Dict[str, Any]] = field(default_factory=list, init=False)
    driver_launched: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        # 调用方不能靠传参把全局未获批改成已获批开工；approved 仅作观测。
        if not REAL_BROWSER_DRIVER_APPROVED:
            self.approved = False
        if self.session_path:
            self.attach_session(self.session_path)

    def attach_session(self, path: Union[str, Path]) -> Dict[str, Any]:
        """接入夹具会话。只读校验，不登录、不复制到默认会话路径。"""
        data = load_fixture_session(path)
        self.session = data
        self.session_path = str(path)
        return data

    def _refuse_real_driver(self, action: str) -> None:
        raise BrowserDriverNotApprovedError(
            f"{action}被拒绝：浏览器自动化真实驱动尚未获批开工，"
            "不得打开浏览器、不得访问 mp.toutiao.com、不得外发。"
            f"（REAL_BROWSER_DRIVER_APPROVED={REAL_BROWSER_DRIVER_APPROVED}，"
            f"approved={self.approved}，dry_run={self.dry_run}）"
        )

    def record_intent(
        self, content_type: str, payload: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """仅在 dry_run 下记录意图，不打开浏览器、不发网。"""
        if not self.dry_run:
            self._refuse_real_driver("非 dry_run 下的发布意图")
        record = {
            "content_type": content_type,
            "payload": dict(payload or {}),
            "dry_run": True,
            "session_attached": self.session is not None,
            "external_request": False,
        }
        self.intents.append(record)
        return record

    def launch(self, *args: Any, **kwargs: Any) -> None:
        self._refuse_real_driver("launch()")

    def navigate(self, url: str, *args: Any, **kwargs: Any) -> None:
        self._refuse_real_driver(f"navigate({url!r})")

    def open_creator_page(self, *args: Any, **kwargs: Any) -> None:
        self._refuse_real_driver("open_creator_page()")

    def publish(self, *args: Any, **kwargs: Any) -> None:
        self._refuse_real_driver("publish()")


__all__ = [
    "REAL_BROWSER_DRIVER_APPROVED",
    "BrowserAutomationError",
    "BrowserDriverNotApprovedError",
    "BrowserPublishSkeleton",
]
