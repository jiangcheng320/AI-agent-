"""运行报告生成。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..paths import REPORTS_DIR, ensure_dir
from ..scheduler.quota import DAILY_COUNTER_DEFINITIONS as DEFAULT_COUNTER_DEFINITIONS
from ..scheduler.production_stats import video_progress_lines
from ..timeutil import now
from .atomic_files import atomic_write_text

__all__ = [
    "write_json", "render_collect_report", "save_collect_run", "render_status_report",
    "render_pipeline_report", "save_pipeline_run", "latest_report",
    "render_scheduler_report", "save_scheduler_run",
    "render_daily_report", "save_daily_report",
]


def write_json(path: str | Path, data: Any) -> Path:
    p = Path(path)
    ensure_dir(p.parent)
    atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=2))
    return p


def _table(rows: list[list[str]], headers: list[str]) -> str:
    if not rows:
        return "（无数据）\n"
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(str(cell)))
    def line(cells):
        return "| " + " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(cells)) + " |"
    out = [line(headers), "|" + "|".join("-" * (w + 2) for w in widths) + "|"]
    out.extend(line(r) for r in rows)
    return "\n".join(out) + "\n"


def render_collect_report(
    *,
    run_id: str,
    started_at: str,
    finished_at: str,
    config: Any,
    collect_stats: Dict[str, Any],
    enqueue_stats: Optional[Dict[str, Any]] = None,
    queue_stats: Optional[Dict[str, Any]] = None,
) -> str:
    lines = [
        f"# 采集运行报告 · {run_id}",
        "",
        f"- 运行模式：`{getattr(config.app, 'mode', 'dry_run')}`（dry_run={getattr(config, 'is_dry_run', True)}）",
        f"- 开始时间：{started_at}",
        f"- 结束时间：{finished_at}",
        f"- 时区：{getattr(config.app, 'timezone', 'Asia/Shanghai')}",
        "",
        "## 一、数据源结果",
        "",
    ]
    rows = []
    for s in collect_stats.get("sources", []):
        rows.append([
            s.get("name", ""),
            s.get("adapter", ""),
            s.get("status", ""),
            str(s.get("item_count", 0)),
            f"{s.get('elapsed_seconds', 0)}s",
            (f"{s.get('error_type', '')}: {s.get('error', '')}").strip(": "),
        ])
    lines.append(_table(rows, ["数据源", "适配器", "状态", "条目数", "耗时", "错误"]))
    lines += [
        "",
        "## 二、采集统计",
        "",
        f"- 数据源总数：{collect_stats.get('total_sources', 0)}",
        f"- 成功：{collect_stats.get('ok_sources', 0)}，失败：{collect_stats.get('failed_sources', 0)}",
        f"- 原始条目：{collect_stats.get('raw_items', 0)}，去重后：{collect_stats.get('unique_items', 0)}"
        f"（合并重复 {collect_stats.get('merged_duplicates', 0)}）",
        "",
    ]
    if enqueue_stats is not None:
        lines += [
            "## 三、入队结果",
            "",
            f"- 新增任务：{enqueue_stats.get('enqueued', 0)}",
            f"- 已存在跳过：{enqueue_stats.get('skipped_existing', 0)}",
            "",
        ]
    if queue_stats is not None:
        by_status = queue_stats.get("by_status", {})
        active = {k: v for k, v in by_status.items() if v}
        lines += [
            "## 四、队列状态",
            "",
            f"- 任务总数：{queue_stats.get('total', 0)}",
            "- 按状态：" + ("，".join(f"{k}={v}" for k, v in active.items()) or "（空）"),
            f"- 数据库：`{queue_stats.get('db_path', '')}`",
            "",
        ]
    if collect_stats.get("ok_sources", 0) == 0:
        lines += [
            "## ⚠️ 失败报告",
            "",
            "所有数据源均失败，本次未采集到任何有效热点。",
            "",
        ]
    return "\n".join(lines)


def save_collect_run(report_text: str, payload: Dict[str, Any], *, report_dir: Optional[Path] = None) -> Dict[str, str]:
    base = Path(report_dir) if report_dir else REPORTS_DIR
    ensure_dir(base)
    stem = f"collect-{now().strftime('%Y%m%d-%H%M%S')}"
    md_path = base / f"{stem}.md"
    json_path = base / f"{stem}.json"
    md_path.write_text(report_text, encoding="utf-8")
    write_json(json_path, payload)
    return {"markdown": str(md_path), "json": str(json_path)}


def render_status_report(config: Any, queue_stats: Dict[str, Any], *, recover_report: Optional[Dict[str, int]] = None) -> str:
    by_status = queue_stats.get("by_status", {})
    lines = [
        "# 系统状态",
        "",
        f"- 运行模式：`{getattr(config.app, 'mode', 'dry_run')}`（dry_run={getattr(config, 'is_dry_run', True)}）",
        f"- 数据库：`{queue_stats.get('db_path', '')}`",
        f"- 任务总数：{queue_stats.get('total', 0)}",
        "",
        "| 状态 | 数量 |",
        "|---|---|",
    ]
    for k, v in by_status.items():
        lines.append(f"| {k} | {v} |")
    if recover_report:
        lines += ["", "## 中断恢复", "", "```json",
                  json.dumps(recover_report, ensure_ascii=False, indent=2), "```"]
    lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ 生成流水线
def render_pipeline_report(report: Dict[str, Any]) -> str:
    model = report.get("model") or {}
    lines = [
        f"# 内容生成运行报告 · {report.get('started_at', '')}",
        "",
        f"- 运行模式：`{report.get('mode', 'dry_run')}`",
        f"- 开始时间：{report.get('started_at', '')}",
        f"- 结束时间：{report.get('finished_at', '')}",
        f"- 模型：`{model.get('model', '')}`（provider={model.get('provider', '')}，"
        f"来源={model.get('source', '')}，密钥={model.get('api_key', '')}）",
        f"- 端点：{model.get('endpoint', '')}",
        f"- 写作前筛选跳过（按原因统计） {report.get('qualification_skipped') or {}}",
        "",
        "## 一、逐条结果",
        "",
    ]
    rows = []
    for o in report.get("outcomes", []):
        rows.append([
            o.get("content_type", ""),
            (o.get("task_id") or "")[:8],
            o.get("final_status", ""),
            o.get("model_status", ""),
            str(o.get("latency_ms", 0)),
            str(o.get("media_ready")),
            (o.get("reason") or "")[:80],
        ])
    lines.append(_table(rows, ["体裁", "任务", "最终状态", "模型状态", "耗时ms", "素材就绪", "说明"]))
    lines += [
        "",
        "## 二、汇总",
        "",
        f"- 处理总数：{report.get('total', 0)}，进入候选：{report.get('ok', 0)}，未通过：{report.get('failed', 0)}",
        "- 按最终状态：" + ("，".join(f"{k}={v}" for k, v in (report.get("by_status") or {}).items()) or "（无）"),
        "",
    ]

    errs = [(o.get("content_type", ""), o.get("task_id", "")[:8], e)
            for o in report.get("outcomes", []) for e in (o.get("validation_errors") or [])]
    if errs:
        lines += ["## 三、校验未通过明细", ""]
        lines.append(_table([[c, t, e] for c, t, e in errs][:30],
                            ["体裁", "任务", "问题"]))
        lines.append("")

    media = report.get("media") or {}
    if media:
        lines += [
            "## 四、素材登记",
            "",
            f"- 素材总数：{media.get('total', 0)}，可发布候选：{media.get('publish_candidates', 0)}",
            "- 按权益状态：" + ("，".join(f"{k}={v}" for k, v in (media.get('by_rights_status') or {}).items()) or "（无）"),
            "",
            "> 平台来源素材授权状态为 `unknown`，按规则只登记来源与链接，不下载、不发布。",
            "",
        ]
    recover = report.get("recover")
    if recover:
        lines += ["## 五、中断恢复", "", "```json",
                  json.dumps(recover, ensure_ascii=False, indent=2), "```", ""]
    return "\n".join(lines)


def save_pipeline_run(report: Dict[str, Any], *, report_dir: Optional[Path] = None) -> Dict[str, str]:
    base = Path(report_dir) if report_dir else REPORTS_DIR
    ensure_dir(base)
    stem = f"pipeline-{now().strftime('%Y%m%d-%H%M%S')}"
    md_path = base / f"{stem}.md"
    json_path = base / f"{stem}.json"
    md_path.write_text(render_pipeline_report(report), encoding="utf-8")
    write_json(json_path, report)
    return {"markdown": str(md_path), "json": str(json_path)}


def latest_report(report_dir: Optional[Path] = None) -> Optional[Path]:
    base = Path(report_dir) if report_dir else REPORTS_DIR
    if not base.is_dir():
        return None
    files = sorted(
        list(base.glob("collect-*.md")) + list(base.glob("pipeline-*.md"))
        + list(base.glob("scheduler-*.md")) + list(base.glob("daily-*.md")),
        key=lambda p: p.stat().st_mtime,
    )
    return files[-1] if files else None


# ======================================================================
# 阶段 3.5：调度运行报告与当日日报
# ======================================================================
def _collector_section(collector: Optional[Dict[str, Any]]) -> List[str]:
    if not collector:
        return ["## 一、采集结果", "", "- 本次未执行采集（复用数据库中已有热点）", ""]
    rows = []
    for s in collector.get("sources", []) or []:
        rows.append([
            s.get("name", ""),
            s.get("status", ""),
            str(s.get("item_count", 0)),
            str(s.get("error_type", "")),
            str(s.get("error", ""))[:60],
        ])
    lines = [
        "## 一、采集结果",
        "",
        f"- 数据源：成功 {collector.get('ok_sources', 0)} / 共 {collector.get('total_sources', 0)}"
        f"（失败 {collector.get('failed_sources', 0)}）",
        f"- 去重前 {collector.get('raw_items', 0)} 条 → 去重后 {collector.get('unique_items', 0)} 条"
        f"（合并重复 {collector.get('merged_duplicates', 0)}）",
        "",
    ]
    enq = collector.get("enqueue")
    if enq:
        lines.append(
            f"- 入队：新增 {enq.get('enqueued', 0)}，已存在跳过 {enq.get('skipped_existing', 0)}"
        )
    if collector.get("error"):
        lines.append(f"- ⚠️ 采集阶段异常：{collector['error']}")
    if collector.get("enqueue_error"):
        lines.append(f"- ⚠️ 入队异常：{collector['enqueue_error']}")
    lines += ["", _table(rows, ["数据源", "状态", "条目数", "错误类型", "错误信息"]), ""]
    return lines


def _review_progress(report: Dict[str, Any]) -> List[str]:
    if "review_enabled" not in report:
        return []  # 历史报告缺失审核数据，不推断为零。
    return [
        "- 本次选题审核通过：" + str(report.get("topic_review_pass", "未知")),
        "- 本次内容审核：通过 " + str(report.get("review_pass", "未知"))
        + " / 拒绝 " + str(report.get("review_reject", "未知"))
        + " / 阻塞或未完成 " + str(report.get("review_blocked", "未知"))
        + " / 待人工 " + str(report.get("review_needs_human", "未知"))
        + " / 未执行 " + str(report.get("review_not_run", "未知")),
    ]


def render_scheduler_report(report: Dict[str, Any]) -> str:
    """一次调度运行的完整报告（对应需求第七节）。"""
    quota = report.get("quota") or {}
    budget = report.get("budget") or {}
    before = report.get("counters_before") or {}
    after = report.get("counters_after") or {}
    completion = report.get("quota_completion") or {}

    lines: List[str] = [
        f"# 调度运行报告 · {report.get('run_id', '')}",
        "",
        f"- 运行模式：`{report.get('mode', 'dry_run')}`",
        f"- 触发方式：`{report.get('trigger', 'manual')}`",
        f"- 时区：{report.get('timezone', '')}",
        f"- 开始时间：{report.get('started_at', '')}",
        f"- 结束时间：{report.get('finished_at', '')}",
        f"- 工作实例：`{report.get('worker_id', '')}`",
        f"- 是否执行真实发布：**{'是' if report.get('real_publish_executed') else '否'}**"
        f"（发布通道：`{report.get('publish_channel', 'BLOCKED')}`）",
        "",
    ]
    if report.get("warnings"):
        lines += ["**警告**", ""] + [f"- {w}" for w in report["warnings"]] + [""]

    lines += _collector_section(report.get("collector"))

    lines += [
        "## 二、模型调用与生成",
        "",
        f"- 实际调用模型次数：**{report.get('model_calls', 0)}**"
        f"（预算上限 {budget.get('max_model_calls', '')}，剩余 {budget.get('remaining', '')}）",
        f"- 模型调用成功并拿到文案：{report.get('generated_ok', 0)}",
        f"- 模型调用失败（拿不到可用文案）：{report.get('generated_failed', 0)}",
        f"- 内容质量拦截（模型成功、校验不通过）：{report.get('quality_blocked', 0)}",
        f"- 质量检查通过：{report.get('quality_passed', 0)}",
        *_review_progress(report),
        f"- 复用已有文案（未重复调用模型）：{report.get('generation_reused', 0)}",
        "",
        "> 「模型调用失败」与「内容质量拦截」是两件事：前者是模型没给出可用内容，",
        "> 后者是模型给了内容但没过事实/质量校验。两者都不等于「发布失败」。",
        "",
        "## 三、逐条结果",
        "",
    ]
    rows = []
    for o in report.get("outcomes", []):
        rows.append([
            o.get("content_type", ""),
            (o.get("task_id") or "")[:8],
            o.get("final_status", "") or "-",
            o.get("model_status", "") or "-",
            str(o.get("latency_ms", "")) or "-",
            ",".join(o.get("error_codes") or []) or "-",
            (o.get("reason") or "")[:60],
        ])
    lines.append(_table(rows, ["体裁", "任务", "最终状态", "模型状态", "耗时ms",
                               "拦截码", "说明"]))

    lines += ["", "## 四、配额完成情况", ""]
    qrows = []
    by_status = after.get("by_status") or {}
    for ctype in ("article", "micro_post", "video"):
        item = completion.get(ctype) or {}
        qrows.append([
            ctype,
            str(item.get("target", quota.get(ctype, ""))),
            str(item.get("done", "")),
            str(item.get("deficit", "")),
            str(item.get("quality_ok", "-")),
            str(item.get("publishable", "-")),
        ])
    lines.append(_table(qrows, ["内容类型", "当日目标", "已生成文案", "缺口",
                                "质量通过", "本地候选"]))
    lines += [""] + video_progress_lines(after)
    lines += [
        "",
        f"- 各体裁目标合计：{quota.get('total', '')}",
        f"- 调度生成总量上限：{quota.get('generation_cap', '未知')}；"
        f"剩余生成准入：{after.get('generation_admission_remaining', '未知')}",
        f"- 目标是否达成：{'是' if (after.get('quota_satisfied')) else '否'}"
        f"（总缺口 {after.get('total_deficit', '')}）",
        "",
        "## 五、素材与授权",
        "",
        f"- 素材检查通过（可用，当日登记口径）：{report.get('media_available', 0)}",
        f"- 授权阻塞（当日登记口径）：{report.get('media_blocked', 0)}",
        f"- 授权阻塞存量（全库）：{report.get('media_rights_pool', 0)}",
        "",
        "> 授权不明的素材一律只登记来源与链接，不下载、不进入发布候选；"
        "需要素材的体裁（article / video）在素材被拦截时会停在 `QUALITY_PASSED` 而非 `READY`。",
        "",
        "## 六、发布通道",
        "",
        f"- 通道状态：`{report.get('publish_channel', 'BLOCKED')}`",
        f"- 当日真实发布：**{report.get('published_today', 0)}**"
        f"（每日硬上限 {report.get('publish_daily_cap', '')}，"
        f"剩余额度 {report.get('publish_cap_remaining', '')}）",
        f"- 发布待核实（UNKNOWN）：{report.get('publish_unknown', 0)}",
        "- 本阶段 `publisher.enabled=false`，真实发布数量恒为 **0**"
        "（硬约束，绝不调用真实发布器）",
        "",
        "## 七、持久化计数对比（重启后同样可复现）",
        "",
        f"- 当日已采集热点：{before.get('collected_hotspots', 0)} → {after.get('collected_hotspots', 0)}",
        f"- 当日新入库新闻：{before.get('collected_news', '未知')} → {after.get('collected_news', '未知')}",
        f"- 当日已生成文案：{before.get('generated_total', 0)} → {after.get('generated_total', 0)}",
        f"- 当日质量通过：{before.get('quality_passed', 0)} → {after.get('quality_passed', 0)}",
        f"- 当日发布候选：{before.get('publish_candidates', 0)} → {after.get('publish_candidates', 0)}",
        f"- 当日真实发布：{after.get('published', 0)}",
        "",
    ]

    skipped = report.get("skipped") or {}
    if skipped:
        lines += [
            "## 八、跳过项统计",
            "",
            _table([[k, str(v)] for k, v in skipped.items()], ["原因", "数量"]),
            "",
        ]

    lines += ["## 九、失败项与下一步", ""]
    if report.get("aborted"):
        lines.append(f"- ⛔ 本次运行中止：{report.get('abort_reason', '')}")
    if report.get("failures"):
        lines += ["- 失败项："] + [f"  - {f}" for f in report["failures"]]
    if report.get("next_actions"):
        lines += ["- 建议下一步："] + [f"  - {a}" for a in report["next_actions"]]
    if not report.get("failures") and not report.get("next_actions") and not report.get("aborted"):
        lines.append("- 已满足生成配额。" if report.get("quota_satisfied") is True else "- 未确认生成配额已满足。")

    recover = report.get("recover") or {}
    if recover:
        lines += ["", "## 十、中断恢复", "", "```json",
                  json.dumps(recover, ensure_ascii=False, indent=2), "```"]
    lines.append("")
    return "\n".join(lines)


def save_scheduler_run(report: Dict[str, Any], *,
                       report_dir: Optional[Path] = None) -> Dict[str, str]:
    base = Path(report_dir) if report_dir else REPORTS_DIR
    ensure_dir(base)
    stem = f"scheduler-{report.get('run_id') or now().strftime('%Y%m%d-%H%M%S')}"
    md_path = base / f"{stem}.md"
    json_path = base / f"{stem}.json"
    atomic_write_text(md_path, render_scheduler_report(report))
    write_json(json_path, report)
    return {"markdown": str(md_path), "json": str(json_path)}


def render_daily_report(report: Dict[str, Any]) -> str:
    """当日日报（同一天反复运行会覆盖，反映最新状态）。"""
    after = report.get("counters_after") or {}
    before = report.get("counters_before") or {}
    completion = report.get("quota_completion") or {}
    day = after.get("day") or (report.get("started_at", "")[:10])
    quota = report.get("quota") or {}

    lines = [
        f"# 当日日报 · {day}",
        "",
        f"- 运行 ID：`{report.get('run_id') or '未知'}`",
        "",
        f"- 时区：{report.get('timezone', '')}",
        f"- 生成时间：{report.get('finished_at', '')}",
        f"- 运行模式：`{report.get('mode', 'dry_run')}`（本次触发：`{report.get('trigger', '')}`）",
        f"- 是否执行真实发布：**{'是' if report.get('real_publish_executed') else '否'}**",
        "",
        "## 一、配额完成情况",
        "",
        "| 内容类型 | 当日目标 | 已完成 | 缺口 |",
        "|---|---|---|---|",
    ]
    for ctype in ("article", "micro_post", "video"):
        item = completion.get(ctype) or {}
        lines.append(
            f"| {ctype} | {item.get('target', quota.get(ctype, ''))} "
            f"| {item.get('done', '')} | {item.get('deficit', '')} |"
        )
    lines += [
        "",
        f"目标合计 {quota.get('total', '')}，已生成 {after.get('generated_total', 0)}，"
        f"总缺口 {after.get('total_deficit', '')}。",
        f"调度生成总量上限 {quota.get('generation_cap', '未知')}，"
        f"剩余生成准入 {after.get('generation_admission_remaining', '未知')}。",
        "",
        "> 注：上表「已生成」按**生成成功**计（用于算缺口、避免重复调用模型），"
        "不等于成片或发布授权。视频制作进度及本地候选见第二节。",
        "",
        "## 二、关键计数（来自 SQLite，可跨进程复现）",
        "",
        "每个指标的口径与时间基准见文末「口径说明」，表中的数字都能用一条 SQL 复现。",
        "",
        "| 指标 | 时间基准 | 本次运行前 | 本次运行后 |",
        "|---|---|---|---|",
        f"| 当日采集热点 | created_at=当日 | {before.get('collected_hotspots', 0)} "
        f"| {after.get('collected_hotspots', 0)} |",
        f"| 当日新入库新闻 | created_at=当日 | {before.get('collected_news', '未知')} "
        f"| {after.get('collected_news', '未知')} |",
        f"| 当日模型调用次数 | generated_at=当日 | {before.get('model_calls', 0)} "
        f"| {after.get('model_calls', 0)} |",
        f"| 模型调用失败数 | generated_at=当日 | {before.get('model_call_failed', 0)} "
        f"| {after.get('model_call_failed', 0)} |",
        f"| 文案生成成功数 | generated_at=当日 | {before.get('generated_total', 0)} "
        f"| {after.get('generated_total', 0)} |",
        f"| 质量校验通过数 | generated_at=当日 | {before.get('quality_passed', 0)} "
        f"| {after.get('quality_passed', 0)} |",
        f"| 内容质量拦截数 | generated_at=当日 | {before.get('quality_blocked', 0)} "
        f"| {after.get('quality_blocked', 0)} |",
        f"| 素材今日登记数 | created_at=当日 | {before.get('media_registered', 0)} "
        f"| {after.get('media_registered', 0)} |",
        f"| 素材检查通过数 | created_at=当日 | {before.get('media_checked_ok', 0)} "
        f"| {after.get('media_checked_ok', 0)} |",
        f"| 素材授权阻塞数 | created_at=当日 | {before.get('media_blocked', 0)} "
        f"| {after.get('media_blocked', 0)} |",
        f"| 素材授权阻塞存量 | 全库 | {before.get('media_rights_pool', 0)} "
        f"| {after.get('media_rights_pool', 0)} |",
        f"| 本地 READY 候选 | generated_at=当日 | {before.get('publish_candidates', 0)} "
        f"| {after.get('publish_candidates', 0)} |",
        f"| 发布待核实(UNKNOWN) | 全库 | {before.get('publish_unknown', 0)} "
        f"| {after.get('publish_unknown', 0)} |",
        f"| 真实发布数 | published_at=当日 | {before.get('published_today', 0)} "
        f"| {after.get('published_today', 0)} |",
        "",
        *video_progress_lines(after),
        "",
        "## 三、本次运行明细",
        "",
        f"- 实际调用模型次数：{report.get('model_calls', 0)}",
        f"- 模型调用失败：{report.get('generated_failed', 0)}"
        f"（拿不到可用文案，**不含**质量拦截）",
        f"- 内容质量拦截：{report.get('quality_blocked', 0)}"
        f"（模型成功但校验不通过）",
        f"- 质量校验通过：{report.get('quality_passed', 0)}",
        *_review_progress(report),
        f"- 复用已有文案（未重复调用模型）：{report.get('generation_reused', 0)}",
        f"- 发布通道：`{report.get('publish_channel', 'BLOCKED')}`",
        f"- 当日真实发布：{report.get('published_today', 0)} / 硬上限 "
        f"{report.get('publish_daily_cap', '')}（剩余 {report.get('publish_cap_remaining', '')}）",
        "",
    ]

    codes = (after.get("blocked_by_code") or {})
    if codes:
        lines += [
            "### 内容质量拦截原因分类",
            "",
            _table([[k, str(v)] for k, v in sorted(codes.items(), key=lambda x: -x[1])],
                   ["校验错误码", "条数"]),
            "",
        ]
    if report.get("outcomes"):
        rows = [
            [o.get("content_type", ""), (o.get("task_id") or "")[:8],
             o.get("final_status", "") or "-", (o.get("reason") or "")[:60]]
            for o in report["outcomes"]
        ]
        lines += [_table(rows, ["体裁", "任务", "最终状态", "说明"]), ""]

    lines += ["## 四、失败项与下一步建议", ""]
    if report.get("failures"):
        lines += [f"- 失败：{f}" for f in report["failures"]]
    if report.get("next_actions"):
        lines += [f"- {a}" for a in report["next_actions"]]
    if report.get("aborted"):
        lines.append(f"- 运行中止，{report.get('abort_reason') or '原因未知'}")
    elif not report.get("failures") and not report.get("next_actions"):
        lines.append("- 已满足生成配额。" if report.get("quota_satisfied") is True else "- 未确认生成配额已满足。")
    for warning in report.get("warnings") or []:
        lines.append(f"- 警告 {warning}")
    lines += ["", "## 五、口径说明（读表前请先看这里）", ""]
    definitions = after.get("definitions") or DEFAULT_COUNTER_DEFINITIONS
    for key, desc in definitions.items():
        lines.append(f"- `{key}`：{desc}")
    lines.append("")
    return "\n".join(lines)


def save_daily_report(report: Dict[str, Any], *,
                      report_dir: Optional[Path] = None) -> Dict[str, str]:
    """写当日日报。同一天重复运行会覆盖（日报反映最新状态）。"""
    base = Path(report_dir) if report_dir else REPORTS_DIR
    ensure_dir(base)
    after = report.get("counters_after") or {}
    day = (after.get("day") or (report.get("started_at") or "")[:10]
           or now().strftime("%Y-%m-%d"))
    md_path = base / f"daily-{day}.md"
    json_path = base / f"daily-{day}.json"
    atomic_write_text(md_path, render_daily_report(report))
    write_json(json_path, report)
    return {"markdown": str(md_path), "json": str(json_path)}
