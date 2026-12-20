"""发布通道核验：对「文章 / 微头条 / 视频」逐类给出能不能发的结论与证据。

铁律（对应总执行指令 §十）：

    * 本模块**不发起任何网络请求**，也**不调用** ``ToutiaoPublisher.publish()``。
      它只读配置、查会话文件是否存在、读队列状态，属于纯本地静态核验。
    * 结论只允许是 ``VERIFIED`` / ``BLOCKED`` / ``NOT_VERIFIED`` / ``NEEDS_HUMAN``
      四种之一；没有可复现的真实发布证据，一律不准写 ``VERIFIED``。
    * ``READY`` 只是「本地文案 + 素材都过了闸门、可以交给发布流程」，
      **不等于已发布**。本模块会把这两个数字分开报。
    * 三类通道分别判定，不允许因为「微头条能发」就推断「文章 / 视频能发」。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..timeutil import now_iso

logger = logging.getLogger("ttauto.publisher.channels")

# 结论枚举
VERIFIED = "VERIFIED"
BLOCKED = "BLOCKED"
NOT_VERIFIED = "NOT_VERIFIED"
NEEDS_HUMAN = "NEEDS_HUMAN"

#: 三类通道的静态描述。``entry`` 是创作者后台里对应的发布入口（人工核对用）。
CHANNEL_SPECS: Dict[str, Dict[str, str]] = {
    "article": {
        "channel": "头条号 · 发图文",
        "entry": "https://mp.toutiao.com/profile_v4/graphic/publish",
        "media_required": "是（正文配图，权益检查通过的图片）",
        "api_note": "公开的头条视频发布接入方案不支持文章；未核实其他授权接口",
    },
    "micro_post": {
        "channel": "头条号 · 发微头条",
        "entry": "https://mp.toutiao.com/profile_v4/weitoutiao/publish",
        "media_required": "否（纯文字可发，可不配图）",
        "api_note": "公开的头条视频发布接入方案不支持微头条；未核实其他授权接口",
    },
    "video": {
        "channel": "头条号 · 发视频",
        "entry": "https://mp.toutiao.com/profile_v4/xigua/upload-video",
        "media_required": "是（视频文件，且视频校验需 FFmpeg）",
        "api_note": "抖音开放平台有头条小视频发布文档，需应用审核与用户授权；本仓库尚未接入或验收",
    },
}

#: 默认会话文件名。登录成功后由人工/后续阶段写入，本阶段不存在。
DEFAULT_SESSION_NAME = "toutiao_session.json"


@dataclass
class ChannelCheck:
    """单个体裁的通道核验结果。"""

    content_type: str
    channel: str
    entry: str
    media_required: str
    status: str = BLOCKED
    login_required: bool = True
    session_present: bool = False
    session_path: str = ""
    api_available: str = "未找到公开可用的官方发布 API 文档"
    publisher_mode: str = "dry_run"
    real_publisher_enabled: bool = False
    dry_run: bool = True
    #: 该体裁在队列里「可进入发布流程」的条数（本地状态，不等于已发布）
    ready_count: int = 0
    #: 该体裁今天的真实发布条数（只有平台回执才算）
    published_today: int = 0
    blockers: List[str] = field(default_factory=list)
    evidence: List[str] = field(default_factory=list)
    manual_fallback: str = ""
    next_human_action: str = ""

    @property
    def can_publish_now(self) -> bool:
        return self.status == VERIFIED and self.published_today >= 0 and not self.dry_run

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_type": self.content_type,
            "channel": self.channel,
            "entry": self.entry,
            "media_required": self.media_required,
            "status": self.status,
            "login_required": self.login_required,
            "session_present": self.session_present,
            "session_path": self.session_path,
            "api_available": self.api_available,
            "publisher_mode": self.publisher_mode,
            "real_publisher_enabled": self.real_publisher_enabled,
            "dry_run": self.dry_run,
            "ready_count": self.ready_count,
            "published_today": self.published_today,
            "can_publish_now": self.can_publish_now,
            "blockers": list(self.blockers),
            "evidence": list(self.evidence),
            "manual_fallback": self.manual_fallback,
            "next_human_action": self.next_human_action,
        }


@dataclass
class ChannelReport:
    checked_at: str
    timezone: str
    dry_run: bool
    real_publisher_enabled: bool
    channels: List[ChannelCheck] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def by_type(self, content_type: str) -> Optional[ChannelCheck]:
        for c in self.channels:
            if c.content_type == content_type:
                return c
        return None

    @property
    def any_verified(self) -> bool:
        return any(c.status == VERIFIED for c in self.channels)

    @property
    def all_blocked(self) -> bool:
        return all(c.status in (BLOCKED, NEEDS_HUMAN, NOT_VERIFIED) for c in self.channels)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "timezone": self.timezone,
            "dry_run": self.dry_run,
            "real_publisher_enabled": self.real_publisher_enabled,
            "any_verified": self.any_verified,
            "all_blocked": self.all_blocked,
            "channels": [c.to_dict() for c in self.channels],
            "notes": list(self.notes),
        }


def _session_path(config: Any, project_dir: Optional[Path]) -> Path:
    """会话文件路径：配置里没写就用默认名。"""
    pub = getattr(config, "publisher", None)
    raw = getattr(pub, "session_state", "") if pub is not None else ""
    name = str(raw).strip() or DEFAULT_SESSION_NAME
    p = Path(name)
    if p.is_absolute():
        return p
    base = Path(project_dir) if project_dir else Path(".")
    return base / "data" / p


def check_channels(
    config: Any,
    *,
    queue: Any = None,
    project_dir: Optional[str | Path] = None,
    timezone: str = "Asia/Shanghai",
) -> ChannelReport:
    """逐体裁核验发布通道。全程只读，不发网络请求。

    ``queue`` 可选；给了就顺带统计各类的 ``READY`` 数量与真实发布数量，
    用于反复强调「READY ≠ 已发布」。
    """
    pub = getattr(config, "publisher", None)
    enabled = bool(getattr(pub, "enabled", False)) if pub is not None else False
    mode = "dry_run" if getattr(config, "is_dry_run", True) else "publish"

    sess = _session_path(config, Path(project_dir) if project_dir else None)
    session_present = sess.is_file()

    # 队列统计（可选）
    ready_by_type: Dict[str, int] = {}
    published_by_type: Dict[str, int] = {}
    if queue is not None:
        try:
            from ..queue import READY
            from ..queue.store import count_by_content_type
            from ..scheduler.quota import published_counts_by_type

            # 老任务的 tasks.content_type 列是空的（采集阶段还没体裁），
            # 必须回退到 payload.content.content_type 才能统计准确。
            ready_by_type = count_by_content_type(queue, status=READY)
            published_by_type = published_counts_by_type(queue)
        except Exception as exc:  # pragma: no cover - 队列异常不该拖垮通道核验
            logger.warning("统计队列状态失败：%s", exc)

    report = ChannelReport(
        checked_at=now_iso(timezone),
        timezone=timezone,
        dry_run=getattr(config, "is_dry_run", True),
        real_publisher_enabled=enabled,
    )

    for ct, spec in CHANNEL_SPECS.items():
        chk = ChannelCheck(
            content_type=ct,
            channel=spec["channel"],
            entry=spec["entry"],
            media_required=spec["media_required"],
            session_present=session_present,
            session_path=str(sess),
            api_available=spec["api_note"],
            publisher_mode=mode,
            real_publisher_enabled=enabled,
            dry_run=getattr(config, "is_dry_run", True),
            ready_count=ready_by_type.get(ct, 0),
            published_today=published_by_type.get(ct, 0),
        )

        # 判定顺序：先看有没有可疑的「假成功」，再逐条列出阻塞原因
        if chk.dry_run:
            chk.blockers.append("app.mode=dry_run：发布器只会记录意图，不会外发任何请求")
        if not enabled:
            chk.blockers.append(
                "publisher.enabled=false：真实发布器被硬锁，调用会抛 PublishBlockedError"
            )
        if not session_present:
            chk.blockers.append(
                f"未找到登录会话文件（{sess}），创作者后台处于未登录状态"
            )
        chk.blockers.append(f"{spec['channel']}：{spec['api_note']}，无授权接入方式")

        chk.evidence.extend([
            f"config: app.mode={mode}, publisher.enabled={enabled}",
            f"会话文件存在={session_present}（{sess}）",
            f"本地 READY 条数={chk.ready_count}（这是本地状态，不是已发布）",
            f"平台回执的真实发布条数={chk.published_today}",
        ])

        # 没有会话时，连「后台长什么样」都没法核对 → NEEDS_HUMAN
        if not session_present or not enabled or chk.dry_run:
            chk.status = NEEDS_HUMAN if not session_present else BLOCKED
            chk.next_human_action = (
                "① 在本机浏览器手动登录头条号创作者后台；"
                "② 把登录态导出为 "
                f"{sess.name} 放到 data/ 下（或告之由后续阶段实现）；"
                "③ 人工确认该账号具备发文/发微头条/发视频权限；"
                "④ 之后才允许把 publisher.enabled 打开并做一次真实发布演练"
            )
        else:
            # 配置全开但尚未做过真实演练 → 不能算 VERIFIED
            chk.status = NOT_VERIFIED
            chk.next_human_action = "配置已开启但没有真实发布回执，需先做一次单条演练并保存平台侧证据"

        chk.manual_fallback = (
            "python main.py export --type " + ct + " --limit 5"
            "（导出带草稿横幅的 Markdown，人工复制到后台发布；不产生任何网络请求）"
        )
        report.channels.append(chk)

    report.notes.extend([
        "本报告由纯本地静态核验生成：未登录、未打开浏览器、未向任何平台发送请求。",
        "READY 只代表「本地文案与素材已过闸门」，不代表已发布；真实发布数只能来自平台回执。",
        "三类通道独立判定，任一类未验证不得据此推断其他类可用。",
    ])
    if report.all_blocked:
        report.notes.append(
            "结论：三类通道当前均为不可用（BLOCKED / NEEDS_HUMAN），真实发布数必须为 0。"
        )
    return report


def render_channels_markdown(report: ChannelReport) -> str:
    """把通道核验结果渲染成 Markdown 表。"""
    lines = [
        "# 发布通道核验",
        "",
        f"- 核验时间：{report.checked_at}（{report.timezone}）",
        f"- 运行模式：{'dry_run' if report.dry_run else 'publish'}"
        f"（真实发布器 enabled={report.real_publisher_enabled}）",
        "",
        "| 体裁 | 通道 | 状态 | 登录会话 | 本地 READY | 真实发布 | 主要阻塞原因 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in report.channels:
        main_block = c.blockers[0] if c.blockers else ""
        lines.append(
            f"| {c.content_type} | {c.channel} | **{c.status}** | "
            f"{'有' if c.session_present else '无'} | {c.ready_count} | "
            f"{c.published_today} | {main_block} |"
        )
    lines += ["", "## 逐类明细", ""]
    for c in report.channels:
        lines += [
            f"### {c.content_type} — {c.channel}",
            "",
            f"- 状态：**{c.status}**",
            f"- 发布入口：{c.entry}",
            f"- 素材要求：{c.media_required}",
            f"- 官方 API：{c.api_available}",
            f"- 阻塞项：",
        ]
        lines += [f"  - {b}" for b in c.blockers]
        lines += ["- 证据："]
        lines += [f"  - {e}" for e in c.evidence]
        lines += [
            f"- 人工兜底：{c.manual_fallback}",
            f"- 解除阻塞需要人做的事：{c.next_human_action}",
            "",
        ]
    lines += ["## 说明", ""]
    lines += [f"- {n}" for n in report.notes]
    return "\n".join(lines) + "\n"


__all__ = [
    "ChannelCheck", "ChannelReport", "CHANNEL_SPECS", "check_channels",
    "render_channels_markdown",
    "VERIFIED", "BLOCKED", "NOT_VERIFIED", "NEEDS_HUMAN",
]
