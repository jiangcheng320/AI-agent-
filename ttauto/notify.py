"""运营摘要（digest）与事件通知。

定位（对应总执行指令 §十一）：

    * **只读**：从 SQLite + 调度状态 + 最近报告里读数据，不改任何状态。
    * 输出两版：纯文本（手机上直接读，控制在 20 行内）与 Markdown（留档）。
    * 通知走**出站推送**（webhook），默认关闭；本项目**不开任何监听端口**，
      也不提供无认证的公网管理入口。
    * 远端暂停/恢复这类「写操作」必须走有认证的通道，本模块不提供——
      没有可靠鉴权就不做，避免变成裸奔的远程控制面。

关于 GitHub Actions：它跑在云端容器里，**无法**控制本机 Windows 桌面和浏览器，
因此不能作为本项目的定时执行/发布通道，只能用来跑纯离线的测试。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("ttauto.notify")

#: 摘要里最多列几条失败原因，避免手机屏幕刷不完
MAX_REASONS = 3
#: 纯文本摘要的行数上限（超过就截断并提示看 Markdown）
MAX_TEXT_LINES = 24


@dataclass
class Digest:
    """一屏能看完的运营摘要。"""

    generated_at: str
    timezone: str
    day: str
    scheduler_status: str = ""
    scheduler_owner: str = ""
    heartbeat_age: Optional[float] = None
    next_run_at: str = ""
    last_run_at: str = ""
    last_run_status: str = ""
    # 产能
    target_total: int = 0
    quota_by_type: Dict[str, int] = field(default_factory=dict)
    generated_by_type: Dict[str, int] = field(default_factory=dict)
    quality_ok_by_type: Dict[str, int] = field(default_factory=dict)
    #: 当日生成且当前 READY（"今天可以发"）
    publishable_by_type: Dict[str, int] = field(default_factory=dict)
    #: 全库 READY（含往日积压，**非当日指标**，单独标注避免误读）
    ready_pool_by_type: Dict[str, int] = field(default_factory=dict)
    #: 因素材不合格被拦下的候选（状态 BLOCKED，需补授权素材才能恢复）
    blocked_candidates_by_type: Dict[str, int] = field(default_factory=dict)
    # 拦截
    model_calls: int = 0
    model_call_failed: int = 0
    quality_blocked: int = 0
    blocked_by_code: Dict[str, int] = field(default_factory=dict)
    media_blocked_today: int = 0
    media_rights_pool: int = 0
    # 发布
    publish_candidates: int = 0
    publish_unknown: int = 0
    published_today: int = 0
    publish_daily_cap: int = 0
    # 健康
    alarms: List[str] = field(default_factory=list)
    next_actions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "timezone": self.timezone,
            "day": self.day,
            "scheduler": {
                "status": self.scheduler_status,
                "owner": self.scheduler_owner,
                "heartbeat_age_seconds": self.heartbeat_age,
                "next_run_at": self.next_run_at,
                "last_run_at": self.last_run_at,
                "last_run_status": self.last_run_status,
            },
            "output": {
                "target_total": self.target_total,
                "quota_by_type": dict(self.quota_by_type),
                "generated_by_type": dict(self.generated_by_type),
                "quality_ok_by_type": dict(self.quality_ok_by_type),
                "publishable_by_type": dict(self.publishable_by_type),
                "ready_pool_by_type": dict(self.ready_pool_by_type),
                "blocked_candidates_by_type": dict(self.blocked_candidates_by_type),
                "date_basis": {
                    "publishable_by_type": "当日生成且当前 READY",
                    "ready_pool_by_type": "全库 READY（含往日，非当日）",
                    "blocked_candidates_by_type": "全库 BLOCKED（多为缺授权素材，需人工处理）",
                },
            },
            "blocks": {
                "model_calls": self.model_calls,
                "model_call_failed": self.model_call_failed,
                "quality_blocked": self.quality_blocked,
                "blocked_by_code": dict(self.blocked_by_code),
                "media_blocked_today": self.media_blocked_today,
                "media_rights_pool": self.media_rights_pool,
            },
            "publish": {
                "candidates": self.publish_candidates,
                "unknown": self.publish_unknown,
                "published_today": self.published_today,
                "daily_cap": self.publish_daily_cap,
            },
            "alarms": list(self.alarms),
            "next_actions": list(self.next_actions),
        }

    @property
    def healthy(self) -> bool:
        return not self.alarms


def build_digest(
    config: Any,
    queue: Any,
    *,
    scheduler_state: Any = None,
    media_registry: Any = None,
    timezone: str = "Asia/Shanghai",
    day: str = "",
) -> Digest:
    """从队列/调度状态/素材库组装摘要（只读）。"""
    from .scheduler import DailyQuota, compute_daily_counters
    from .timeutil import now_iso

    tz = timezone or getattr(getattr(config, "app", None), "timezone", "Asia/Shanghai")
    now = now_iso(tz)
    day = day or now[:10]

    quota = DailyQuota.from_config(config)
    cap = getattr(getattr(config, "limits", None), "publish_daily_cap", 10)
    counters = compute_daily_counters(
        queue, quota, day=day, media_registry=media_registry, publish_daily_cap=cap,
    )

    d = Digest(generated_at=now, timezone=tz, day=day)
    d.target_total = int(getattr(quota, "total", 0) or 0)
    d.quota_by_type = {
        "article": int(getattr(quota, "article", 0) or 0),
        "micro_post": int(getattr(quota, "micro_post", 0) or 0),
        "video": int(getattr(quota, "video", 0) or 0),
    }
    d.generated_by_type = dict(getattr(counters, "generated_by_type", {}) or {})
    d.quality_ok_by_type = dict(getattr(counters, "quality_ok_by_type", {}) or {})
    d.publishable_by_type = dict(getattr(counters, "publishable_by_type", {}) or {})
    try:
        from .queue import BLOCKED, READY
        from .queue.store import count_by_content_type

        d.ready_pool_by_type = count_by_content_type(queue, status=READY)
        d.blocked_candidates_by_type = count_by_content_type(queue, status=BLOCKED)
    except Exception as exc:  # pragma: no cover
        logger.warning("统计全库 READY 失败：%s", exc)
    d.model_calls = int(getattr(counters, "model_calls", 0) or 0)
    d.model_call_failed = int(getattr(counters, "model_call_failed", 0) or 0)
    d.quality_blocked = int(getattr(counters, "quality_blocked", 0) or 0)
    d.blocked_by_code = dict(getattr(counters, "blocked_by_code", {}) or {})
    d.media_blocked_today = int(getattr(counters, "media_blocked", 0) or 0)
    d.media_rights_pool = int(getattr(counters, "media_rights_pool", 0) or 0)
    d.publish_candidates = int(getattr(counters, "publish_candidates", 0) or 0)
    d.publish_unknown = int(getattr(counters, "publish_unknown", 0) or 0)
    d.published_today = int(getattr(counters, "published_today", 0) or 0)
    d.publish_daily_cap = int(getattr(counters, "publish_daily_cap", cap) or 0)

    if scheduler_state is not None:
        try:
            info = scheduler_state.status()
            d.scheduler_status = str(info.get("status") or "")
            d.scheduler_owner = str(info.get("owner") or "")
            d.heartbeat_age = info.get("heartbeat_age_seconds")
            d.next_run_at = str(info.get("next_daily_run_at") or "")
            d.last_run_at = str(info.get("last_run_at") or "")
            d.last_run_status = str(info.get("last_run_status") or "")
            if d.scheduler_status != "RUNNING":
                d.alarms.append("调度器未运行：今天的自动任务不会执行")
            elif isinstance(d.heartbeat_age, (int, float)) and d.heartbeat_age > 900:
                d.alarms.append(f"调度心跳偏旧（{d.heartbeat_age:.0f}s），可能卡死")
        except Exception as exc:  # pragma: no cover - 状态读取失败不该阻断摘要
            d.alarms.append(f"读取调度状态失败：{type(exc).__name__}")

    if d.model_call_failed > 0:
        d.alarms.append(f"模型调用失败 {d.model_call_failed} 次（检查密钥/网络/额度）")
    if d.publish_unknown > 0:
        d.alarms.append(
            f"有 {d.publish_unknown} 条发布结果未知，必须先去平台核对，禁止直接重发"
        )
    if d.published_today > d.publish_daily_cap:
        d.alarms.append("今日真实发布数超过硬上限，属异常，需立即人工核查")
    if d.media_rights_pool > 0 and d.publish_candidates == 0:
        d.alarms.append(
            f"素材库有 {d.media_rights_pool} 条权益未通过的素材，阻塞了发布候选"
        )

    # 下一步建议（按优先级，最多 3 条）
    if d.published_today == 0 and d.publish_candidates > 0:
        d.next_actions.append("有可发布内容但未发布：确认发布通道后人工发布或导出草稿")
    if d.quality_blocked > 0:
        codes = "、".join(f"{k}×{v}" for k, v in d.blocked_by_code.items()) or "未分类"
        d.next_actions.append(f"内容质量拦截 {d.quality_blocked} 条（{codes}），需人工改写")
    if d.media_rights_pool > 0:
        d.next_actions.append("补充有授权的素材（asset-import 提供授权依据）")
    if d.publish_candidates > 0:
        d.next_actions.append("导出草稿：python main.py export")
    if not d.next_actions:
        d.next_actions.append("无需人工介入")
    return d


def render_digest_text(d: Digest) -> str:
    """手机友好纯文本摘要（≤ 24 行）。"""
    def _fmt(m: Dict[str, int]) -> str:
        return "，".join(f"{k}={v}" for k, v in m.items()) if m else "无"

    lines = [
        f"【运营摘要】{d.day}（{d.timezone}）",
        f"调度：{d.scheduler_status or '未知'}"
        f"（心跳 {d.heartbeat_age if d.heartbeat_age is not None else '-'}s）"
        f" 下次 {d.next_run_at or '-'}",
        f"目标 {d.target_total}（{_fmt(d.quota_by_type)}）",
        f"今日生成：模型 {d.model_calls} 次/失败 {d.model_call_failed}；"
        f"质量通过 {_fmt(d.quality_ok_by_type)}",
        f"今日可发：{_fmt(d.publishable_by_type)}"
        f"｜全库积压 READY：{_fmt(d.ready_pool_by_type)}（含往日，非当日）",
        f"因素材被拦的候选：{_fmt(d.blocked_candidates_by_type)}（补授权素材才能恢复）",
        f"拦截：质量 {d.quality_blocked}"
        f"（{_fmt(d.blocked_by_code)}）；素材今日阻塞 {d.media_blocked_today}"
        f"／库存 {d.media_rights_pool}",
        f"发布：候选 {d.publish_candidates}｜待核实 {d.publish_unknown}｜"
        f"真实发布 {d.published_today}/{d.publish_daily_cap}",
    ]
    if d.alarms:
        lines.append("异常：")
        lines += [f"  ! {a}" for a in d.alarms[:MAX_REASONS]]
    else:
        lines.append("异常：无")
    lines.append("下一步：")
    lines += [f"  - {a}" for a in d.next_actions[:MAX_REASONS]]
    lines.append("提示：真实发布数只认平台回执，READY 不等于已发布。")
    if len(lines) > MAX_TEXT_LINES:
        lines = lines[:MAX_TEXT_LINES] + ["…（已截断，完整内容见 Markdown 版）"]
    return "\n".join(lines)


def render_digest_markdown(d: Digest) -> str:
    """留档用 Markdown 摘要。"""
    def _table(m: Dict[str, int], left: str) -> List[str]:
        if not m:
            return [f"| {left} | — |"]
        return [f"| {k} | {v} |" for k, v in m.items()]

    out = [
        f"# 运营摘要 {d.day}",
        "",
        f"- 生成时间：{d.generated_at}（{d.timezone}）",
        f"- 调度状态：{d.scheduler_status or '未知'}"
        f"（owner={d.scheduler_owner or '-'}，心跳={d.heartbeat_age}s）",
        f"- 下次执行：{d.next_run_at or '（未排程）'}",
        f"- 上次执行：{d.last_run_at or '（无）'} → {d.last_run_status or '-'}",
        "",
        "## 产能（今日）",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 运营目标（三类之和） | {d.target_total} |",
        f"| 今日目标分布 | "
        f"{'，'.join(f'{k}={v}' for k, v in d.quota_by_type.items()) or '—'} |",
        f"| 模型调用 | {d.model_calls} |",
        f"| 模型调用失败 | {d.model_call_failed} |",
        f"| 内容质量拦截 | {d.quality_blocked} |",
        f"| 素材今日阻塞 | {d.media_blocked_today} |",
        f"| 素材库存权益未通过 | {d.media_rights_pool} |",
        f"| 可进入发布流程（当日生成） | {d.publish_candidates} |",
        f"| 全库 READY（含往日积压，非当日） | "
        f"{sum(d.ready_pool_by_type.values())} |",
        f"| 因素材被拦的候选（BLOCKED，待补授权） | "
        f"{sum(d.blocked_candidates_by_type.values())} |",
        f"| 发布结果待核实 | {d.publish_unknown} |",
        f"| 真实发布 | {d.published_today} / 上限 {d.publish_daily_cap} |",
        "",
        "## 按体裁",
        "",
        "| 体裁 | 今日生成 | 质量通过 | 今日可发 | 全库 READY（非当日） | 因素材被拦（BLOCKED） |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for ct in sorted(set(d.generated_by_type) | set(d.quality_ok_by_type)
                     | set(d.publishable_by_type) | set(d.ready_pool_by_type)
                     | set(d.blocked_candidates_by_type)):
        out.append(
            f"| {ct} | {d.generated_by_type.get(ct, 0)} | "
            f"{d.quality_ok_by_type.get(ct, 0)} | "
            f"{d.publishable_by_type.get(ct, 0)} | "
            f"{d.ready_pool_by_type.get(ct, 0)} | "
            f"{d.blocked_candidates_by_type.get(ct, 0)} |"
        )
    out += ["", "## 拦截原因分布", "", "| 错误码 | 次数 |", "| --- | --- |"]
    out += _table(d.blocked_by_code, "错误码")
    out += ["", "## 异常与下一步", ""]
    out += [f"- ⚠️ {a}" for a in d.alarms] or ["- 无异常"]
    out += [f"- → {a}" for a in d.next_actions]
    out += ["", "> READY 只代表本地可发；真实发布数只能来自平台回执。"]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------- 推送
def push_webhook(
    config: Any, text: str, *, timeout: float = 10.0
) -> Dict[str, Any]:
    """把摘要推送到配置的 webhook（默认关闭）。

    这是**出站**请求，不需要开任何端口。没配置或没启用就直接跳过，
    绝不假装推送成功。
    """
    notify = getattr(config, "notify", None)
    enabled = bool(getattr(notify, "enabled", False)) if notify is not None else False
    url = str(getattr(notify, "webhook_url", "") or "").strip() if notify is not None else ""

    if not enabled:
        return {"ok": False, "skipped": True, "reason": "notify.enabled=false"}
    if not url:
        return {"ok": False, "skipped": True, "reason": "notify.webhook_url 未配置"}
    if not url.lower().startswith("https://"):
        return {"ok": False, "skipped": True,
                "reason": "webhook 必须是 https，避免明文外发运营数据"}

    try:
        import requests

        resp = requests.post(
            url,
            data=json.dumps({"msgtype": "text", "text": {"content": text}},
                            ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
    except Exception as exc:
        logger.warning("推送失败：%s", exc)
        return {"ok": False, "skipped": False, "reason": f"{type(exc).__name__}: {exc}"}

    ok = 200 <= resp.status_code < 300
    if not ok:
        logger.warning("推送返回 %s", resp.status_code)
    return {"ok": ok, "skipped": False, "status_code": resp.status_code}


__all__ = [
    "Digest", "build_digest", "render_digest_text", "render_digest_markdown",
    "push_webhook", "MAX_TEXT_LINES",
]
