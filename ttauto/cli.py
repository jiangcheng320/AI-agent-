"""命令行入口：check / init / test / run / status / report。"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .paths import (
    CONFIG_FILE,
    DATA_DIR,
    LOGS_DIR,
    MEDIA_DIR,
    PROJECT_ROOT,
    REPORTS_DIR,
    ensure_dir,
)
from .config import ConfigError, adapter_key_by_name, load_config
from .db_guard import DatabasePathError, DatabaseWriteRefused
from .logging_setup import setup_logging
from .queue import TaskQueue
from .collector import CollectorService
from .collector.errors import CollectorError
from .reports import render_collect_report, render_status_report, save_collect_run, write_json
from .timeutil import now, now_iso

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ALL_SOURCES_FAILED = 2
EXIT_TESTS_FAILED = 3


# --------------------------------------------------------------------- 工具
def _print(title: str, rows: List[List[str]], headers: List[str]) -> None:
    print(f"\n{title}")
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(str(c)))
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    print(sep)
    print("|" + "|".join(f" {h.ljust(widths[i])} " for i, h in enumerate(headers)) + "|")
    print(sep)
    for r in rows:
        print("|" + "|".join(f" {str(c).ljust(widths[i])} " for i, c in enumerate(r)) + "|")
    print(sep)


def _build_queue(config) -> TaskQueue:
    return TaskQueue(
        config.db_path,
        busy_timeout_ms=config.database.busy_timeout_ms,
        journal_mode=config.database.journal_mode,
        max_attempts=config.queue.max_attempts,
        recover_running_to=config.queue.recover_running_to,
        recover_publishing_to=config.queue.recover_publishing_to,
        timezone=config.app.timezone,
    )


def _refuse_if_scheduler_disabled(config, action: str) -> Optional[int]:
    """scheduler.enabled 为 false（含省略该段、默认 false）时拒绝并返回错误码。"""
    if not config.scheduler.enabled:
        print(f"scheduler.enabled=false，{action}", file=sys.stderr)
        return EXIT_ERROR
    return None


def _assert_queue_write_allowed(config, what: str = "队列写入") -> None:
    """在任何实质副作用之前，复用已有写库守门。未授权则抛 DatabaseWriteRefused。"""
    from . import db_guard

    db_guard.assert_write_allowed(config.db_path, what=what)


# ------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if getattr(args, "network", False):
        # 联网探测是实质副作用：先过已有写库守门，未授权则在建目录/建库/联网之前拒绝。
        _assert_queue_write_allowed(config, what="联网探测（check --network）")
    setup_logging(config.app.log_level, to_file=False, force=True)

    rows: List[List[str]] = []

    py_ok = sys.version_info >= (3, 10)
    rows.append(["Python 解释器", sys.executable, sys.version.split()[0],
                 "READY" if py_ok else "BLOCKED"])

    deps = ["requests", "yaml", "dotenv", "pytest", "sqlalchemy", "apscheduler", "PIL"]
    import importlib.util

    missing = [d for d in deps if importlib.util.find_spec(d) is None]
    rows.append(["依赖包", ", ".join(deps), "全部就绪" if not missing else f"缺失 {missing}",
                 "READY" if not missing else "BLOCKED"])

    rows.append(["配置文件", str(config.source_file or "（使用内置默认值）"),
                 f"mode={config.app.mode}", "READY" if config.source_file else "NOT_VERIFIED"])

    db_ok = True
    db_msg = str(config.db_path)
    try:
        from . import db_guard

        if not config.db_path.parent.is_dir():
            # 普通 check 只是自检：库目录缺失时，只有已获写入授权（同一 write_policy 口径）
            # 才建目录；未授权则只报告、不创建，不再顺带写盘。
            allowed, reason = db_guard.write_policy(config.db_path)
            if not allowed:
                raise db_guard.DatabaseWriteRefused(
                    f"库目录不存在，未获写入授权，不创建：{config.db_path.parent}；{reason}")
            ensure_dir(config.db_path.parent)
        q = _build_queue(config)
        q.init_db()
        q.close()
    except Exception as exc:  # pragma: no cover - 环境相关
        db_ok = False
        db_msg = f"{config.db_path} -> {exc}"
    rows.append(["SQLite 数据库", db_msg, "可初始化" if db_ok else "初始化失败",
                 "READY" if db_ok else "BLOCKED"])

    from .media import ffmpeg as ffmpeg_probe

    cap = ffmpeg_probe.detect(config.media.ffmpeg_path, use_cache=False,
                              timezone=config.app.timezone)
    rows.append([
        "FFmpeg",
        cap.ffmpeg_path or "未找到",
        cap.summary() if cap.available else "视频仅做容器级检查，状态记 DEFERRED",
        "READY" if cap.available else "BLOCKED",
    ])
    if cap.available:
        rows.append([
            "FFprobe",
            cap.ffprobe_path or "未安装",
            ("用于结构化解析时长/分辨率/音视频流" if cap.ffprobe_path
             else "改用 ffmpeg -i 解析（结论同样基于真实文件），不影响视频校验结论"),
            "READY" if cap.ffprobe_path else "NOT_VERIFIED",
        ])

    sources = ", ".join(s.name for s in config.enabled_sources)
    rows.append(["采集源配置", sources or "（无）", f"{len(config.enabled_sources)} 个启用",
                 "READY" if config.enabled_sources else "BLOCKED"])

    rows.append(["运行模式", config.app.mode, f"dry_run={config.is_dry_run}",
                 "READY" if config.is_dry_run else "NOT_VERIFIED"])

    if args.network:
        svc = CollectorService(config)
        for adapter in svc.build_adapters():
            try:
                adapter.collect()
                rows.append([f"网络探测:{adapter.name}", adapter.url, "接口可用", "READY"])
            except CollectorError as exc:
                rows.append([f"网络探测:{adapter.name}", adapter.url,
                             f"{type(exc).__name__}: {exc}"[:60], "NOT_VERIFIED"])

    _print("环境检查报告", rows, ["检查项", "详情", "说明", "状态"])
    # FFmpeg/ffprobe 缺失只影响视频深度校验（媒体状态会诚实记为 DEFERRED），
    # 不阻断采集/文案/图片链路，所以不计入硬阻塞。
    soft = {"FFmpeg", "FFprobe"}
    hard_blocked = [r for r in rows if r[3] == "BLOCKED" and r[0] not in soft]
    return EXIT_OK if not hard_blocked else EXIT_ERROR


# -------------------------------------------------------------------- init
def cmd_init(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    # 建目录 / 建库 / 中断恢复都会写：未授权则在任何副作用之前拒绝。
    _assert_queue_write_allowed(config, what="初始化（init）")
    setup_logging(config.app.log_level, to_file=False, force=True)

    created = []
    for d in (DATA_DIR, LOGS_DIR, MEDIA_DIR, REPORTS_DIR, config.media_dir):
        ensure_dir(d)
        created.append(str(d))

    q = _build_queue(config)
    q.init_db()
    recover = q.recover_interrupted()
    stats = q.stats()
    q.close()

    print("初始化完成（可重复执行，不会破坏已有数据）")
    print("  已确保目录：")
    for c in sorted(set(created)):
        print(f"    - {c}")
    print(f"  数据库：{config.db_path}")
    print(f"  任务总数：{stats['total']}")
    print(f"  中断恢复：{json.dumps(recover, ensure_ascii=False)}")
    return EXIT_OK


# -------------------------------------------------------------------- test
def cmd_test(args: argparse.Namespace) -> int:
    import os

    # V4.1.4 / P0-5：测试必须跑在明确声明的测试库上。
    # 没声明就拒绝启动 pytest —— 否则测试可能连到真实库跑 DDL/写入。
    declared = str(os.environ.get("TTAUTO_DB_ROLE", "")).strip().lower()
    if declared != "test":
        print("拒绝运行测试：未声明测试数据库。\n"
              "请先设置 TTAUTO_DB_ROLE=test（tests/conftest.py 也会自动设置），"
              "或使用 --db 指向临时库。\n"
              "这条限制是为了防止测试直接跑在真实库上执行建表与写入。",
              file=sys.stderr)
        return EXIT_ERROR

    cmd = [sys.executable, "-m", "pytest", "-q"]
    env = dict(os.environ)
    if args.live:
        cmd += ["-m", "live"]
        env["TTAUTO_LIVE"] = "1"
    elif args.all:
        env["TTAUTO_LIVE"] = "1"
    if args.k:
        cmd += ["-k", args.k]
    print("运行测试：" + " ".join(cmd)
          + ("（含真实网络测试）" if env.get("TTAUTO_LIVE") == "1" else "（离线）"))
    proc = subprocess.run(cmd, cwd=str(PROJECT_ROOT), env=env)
    return EXIT_OK if proc.returncode == 0 else EXIT_TESTS_FAILED


# --------------------------------------------------------------------- run
def cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)

    if not config.is_dry_run and not args.allow_publish:
        print("拒绝执行：当前配置为 publish 模式。阶段 2 只允许 dry_run。"
              "如确认需要，请显式加 --allow-publish。", file=sys.stderr)
        return EXIT_ERROR

    _assert_queue_write_allowed(config)
    setup_logging(config.app.log_level, force=True)

    q = _build_queue(config)
    q.init_db()
    recover = q.recover_interrupted()

    if args.source:
        wanted = set(args.source)
        for s in config.collector.sources:
            s.enabled = s.name in wanted
        missing = wanted - {s.name for s in config.collector.sources}
        if missing:
            print(f"未知数据源：{sorted(missing)}", file=sys.stderr)
            return EXIT_ERROR

    started_at = now_iso(config.app.timezone)
    service = CollectorService(config)
    result = service.collect()
    enqueue_stats = None
    if not args.no_enqueue and result.any_success:
        enqueue_stats = service.enqueue(q, result)
    queue_stats = q.stats()
    q.close()
    finished_at = now_iso(config.app.timezone)

    run_id = now().strftime("%Y%m%d-%H%M%S")
    text = render_collect_report(
        run_id=run_id, started_at=started_at, finished_at=finished_at, config=config,
        collect_stats=result.stats(), enqueue_stats=enqueue_stats, queue_stats=queue_stats,
    )
    payload = {
        "run_id": run_id,
        "mode": config.app.mode,
        "started_at": started_at,
        "finished_at": finished_at,
        "collector": result.stats(),
        "enqueue": enqueue_stats,
        "queue": queue_stats,
        "recover": recover,
    }
    paths = save_collect_run(text, payload)

    _print("采集结果", [
        [o.name, o.status, str(o.item_count), round(o.elapsed_seconds, 2),
         (f"{o.error_type}: {o.error}"[:70] if not o.ok else "")]
        for o in result.outcomes
    ], ["数据源", "状态", "条目数", "耗时(s)", "错误"])

    print(f"\n原始 {result.raw_item_count} 条 → 去重后 {len(result.items)} 条"
          f"（合并重复 {result.merged_duplicates}）")
    if enqueue_stats:
        print(f"入队：新增 {enqueue_stats['enqueued']}，已存在跳过 {enqueue_stats['skipped_existing']}")
    print(f"队列总数：{queue_stats['total']}")
    if recover and any(recover.values()):
        print(f"中断恢复：{json.dumps(recover, ensure_ascii=False)}")
    print(f"报告：{paths['markdown']}")

    if result.all_failed:
        print("\n" + result.failure_report(), file=sys.stderr)
        return EXIT_ALL_SOURCES_FAILED
    if not result.any_success:
        return EXIT_ALL_SOURCES_FAILED
    return EXIT_OK


# ----------------------------------------------------------------- generate
def _build_media_service(config):
    from .media import MediaRegistry, MediaService

    registry = MediaRegistry(
        config.db_path,
        busy_timeout_ms=config.database.busy_timeout_ms,
        journal_mode=config.database.journal_mode,
        timezone=config.app.timezone,
    )
    registry.init_db()
    service = MediaService(
        registry,
        media_dir=config.media_dir,
        allowed_image_ext=config.media.allowed_image_ext,
        allowed_video_ext=config.media.allowed_video_ext,
        max_file_size_mb=config.media.max_file_size_mb,
        timezone=config.app.timezone,
        require_media_for=config.media.require_media_for,
        ffmpeg_path=config.media.ffmpeg_path,
    )
    return registry, service


def cmd_generate(args: argparse.Namespace) -> int:
    """用真实模型为已采集的热点生成文案，并推进队列状态（不发布）。"""
    from contextlib import ExitStack
    from .scheduler.runner import build_review_orchestrator
    from .scheduler.runtime import SchedulerState, new_owner_id
    from .scheduler.quota import DailyQuota, compute_daily_counters
    from .scheduler.run_limits import effective_run_limit
    from .timeutil import now_iso
    from .pipeline import ContentPipeline
    from .writer.model_client import ModelNotConfigured, build_model_client
    from .writer.service import ContentGenerationService

    config = load_config(args.config)

    if not config.is_dry_run and not args.allow_publish:
        print("拒绝执行：当前为 publish 模式，阶段 3 只允许 dry_run。", file=sys.stderr)
        return EXIT_ERROR

    _assert_queue_write_allowed(config)
    setup_logging(config.app.log_level, force=True)

    try:
        client = build_model_client(config)
    except ModelNotConfigured as exc:
        print(f"模型不可用（BLOCKED）：{exc}", file=sys.stderr)
        print("请设置环境变量 TTAUTO_LLM_API_KEY，或确保本机模型配置可读。",
              file=sys.stderr)
        return EXIT_ERROR

    spec = client.spec
    print("模型：" + json.dumps(spec.safe, ensure_ascii=False))

    review = build_review_orchestrator(config, config.app.timezone)
    if review is None:
        print("BLOCKED：生成命令需要启用 quality.enabled。", file=sys.stderr)
        return EXIT_ERROR
    with ExitStack() as stack:
        queue = _build_queue(config)
        stack.callback(queue.close)
        queue.init_db()
        state = SchedulerState(queue, timezone=config.app.timezone,
                               lock_stale_seconds=config.scheduler.lock_stale_seconds)
        owner = new_owner_id()
        acquired = state.acquire(owner)
        if not acquired.ok:
            print(f"生成暂停：{acquired.reason}", file=sys.stderr)
            return EXIT_ERROR
        stack.callback(state.release, owner)
        day = now_iso(config.app.timezone)[:10]

        def active():
            current = state.get_all()
            return (current.get("owner") == owner and current.get("status") == "RUNNING"
                    and current.get("stop_requested") == "0"
                    and now_iso(config.app.timezone)[:10] == day)

        if not active():
            print("实例已停止、被接管或已跨日，取消生成", file=sys.stderr)
            return EXIT_ERROR
        recover = queue.recover_interrupted()
        counters = compute_daily_counters(queue, DailyQuota.from_config(config), day=day)
        limit = min(counters.generation_admission_remaining,
                    effective_run_limit(config.scheduler.max_tasks_per_run),
                    effective_run_limit(config.scheduler.max_model_calls_per_run))
        registry, media_service = _build_media_service(config)
        stack.callback(registry.close)
        generator = ContentGenerationService(
            client, timezone=config.app.timezone, prompt_version=config.llm.prompt_version
        )
        from .media.ark_image_generator import build_illustrator
        pipeline = ContentPipeline(
            config, queue, generator, media_service, review=review, illustrator=build_illustrator())
        content_types = args.type or list(config_types())
        report = pipeline.run_batch(content_types=content_types, per_type=args.per_type,
                                    eligible_only=args.eligible_only, max_attempts=limit,
                                    deficits=counters.deficits(), active=active)
        report["generation_cap"] = counters.quota.generation_cap
        report["generation_admission_remaining_before"] = counters.generation_admission_remaining
        report["attempt_limit"] = limit
        if report.get("stopped"):
            print("实例已停止、被接管或已跨日，停止后续生成", file=sys.stderr)
        if limit == 0 or not any(counters.deficit(t) for t in content_types):
            print("当日或本次生成额度已用尽，未派发任务", file=sys.stderr)
        report["model"] = spec.safe
        report["mode"] = config.app.mode
        report["recover"] = recover
        queue_stats = queue.stats()
        media_stats = registry.stats()
        report["queue"] = queue_stats
        report["media"] = media_stats

    if report["qualification_skipped"]:
        print("生成前跳过（按选题资质）", report["qualification_skipped"])
    _print("生成结果", [
        [o["content_type"], o["task_id"][:8], o["final_status"], o["model_status"],
         str(o["latency_ms"]), (o["reason"] or "")[:60]]
        for o in report["outcomes"]
    ], ["体裁", "任务", "最终状态", "模型状态", "耗时ms", "说明"])

    print(f"\n总计 {report['total']} 条：成功进入候选 {report['ok']}，未通过 {report['failed']}")
    stats = report.get("by_status", {})
    if stats:
        print("按最终状态：" + "，".join(f"{k}={v}" for k, v in stats.items()))
    print(f"队列：{queue_stats['total']} 条")
    print(f"素材：{media_stats['total']} 条，可发布候选 {media_stats['publish_candidates']} 条")

    from .reports import save_pipeline_run

    paths = save_pipeline_run(report)
    print(f"报告：{paths['markdown']}")
    return EXIT_OK if report["ok"] and not report.get("stopped") else EXIT_ERROR


def config_types() -> tuple:
    from .writer import CONTENT_TYPES

    return CONTENT_TYPES


def cmd_assets(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    registry, _ = _build_media_service(config)
    if args.json:
        print(json.dumps(registry.stats(), ensure_ascii=False, indent=2))
        registry.close()
        return EXIT_OK
    stats = registry.stats()
    _print("素材登记状态", [[k, str(v)] for k, v in stats["by_rights_status"].items()],
           ["权益状态", "数量"])
    print(f"\n素材总数：{stats['total']}    可发布候选：{stats['publish_candidates']}")
    print("按类型：" + "，".join(f"{k}={v}" for k, v in stats["by_media_type"].items()))
    blocked = registry.count_rights_blocked()
    from .media.registry import RIGHTS_ALLOWED

    print(f"权益未通过（全库，rights 不属于 {sorted(RIGHTS_ALLOWED)}）："
          f"{blocked} 条 → 一律不进入发布候选")
    records = registry.list_all(limit=args.limit)
    if records:
        _print("最近登记的素材", [
            [r.asset_id[:8], r.media_type, r.rights_status, r.download_status,
             r.verification_status or "-", (r.local_path or r.source_url)[-30:],
             (r.failure_reason or "-")[:34]]
            for r in records
        ], ["asset_id", "类型", "权益", "下载", "校验", "路径/来源", "阻塞原因"])
    print("\n说明：rights=unknown 表示「能访问到」但「没有转载许可」，按规则只登记来源、"
          "不下载、不发布。要放行，请用 asset-import 提供 --evidence（授权依据）并把 "
          "--rights 设为 " + "/".join(sorted(RIGHTS_ALLOWED)) + " 之一。")
    registry.close()
    return EXIT_OK


def cmd_asset_import(args: argparse.Namespace) -> int:
    """登记一份素材（本地文件 / 仅链接）。默认权益 unknown，会被闸门拦截。"""
    config = load_config(args.config)
    # 登记会写素材库并可能拷贝文件：未授权则在打开素材库之前拒绝。权益判定不变。
    _assert_queue_write_allowed(config, what="素材登记（asset-import）")
    registry, service = _build_media_service(config)
    result = service.import_asset(
        source_url=args.source_url,
        media_type=args.media_type,
        trend_id=args.trend_id,
        rights_status=args.rights,
        license_evidence=args.evidence or "",
        usage_restrictions=args.restrictions or "",
        source_platform=args.platform or "",
        local_file=args.file,
        reason=args.reason or "",
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    verdict = "可进入发布候选" if result.record.publish_candidate else "不进入发布候选"
    print(f"\n结论：{verdict}")
    registry.close()
    return EXIT_OK


# -------------------------------------------------------------- scheduler
def _build_runner(config, *, worker_id: Optional[str] = None):
    """组装 DailyRunner 所需的全部依赖。返回 (runner, queue, registry, client)。

    模型不可用时抛 ``ModelNotConfigured``，由调用方决定如何报告（BLOCKED）。
    """
    from .collector import CollectorService
    from .scheduler import DailyRunner
    from .writer.model_client import build_model_client
    from .writer.service import ContentGenerationService

    client = build_model_client(config)
    queue = _build_queue(config)
    queue.init_db()
    registry, media_service = _build_media_service(config)
    generator = ContentGenerationService(
        client, timezone=config.app.timezone, prompt_version=config.llm.prompt_version
    )
    collector_service = CollectorService(config)
    from .collector.http import HttpClient
    from .collector.news import NewsCollectorService

    news_collector_service = NewsCollectorService(
        http=HttpClient(
            timeout_seconds=config.collector.timeout_seconds,
            max_retries=config.collector.max_retries,
            backoff_base_seconds=config.collector.backoff_base_seconds,
        ),
        timezone=config.app.timezone,
        min_content_length=config.news.min_content_length,
        min_interval_seconds=config.news.min_interval_seconds,
    )
    runner = DailyRunner(
        config, queue, generator,
        media_service=media_service, media_registry=registry,
        collector_service=collector_service,
        news_collector_service=news_collector_service,
        worker_id=worker_id,
    )
    return runner, queue, registry, client


def cmd_scheduler_status(args: argparse.Namespace) -> int:
    """查看调度状态：实例锁 / 心跳 / 计划 / 当日配额完成情况。"""
    from .scheduler import DailyQuota, SchedulerState, compute_daily_counters
    from .config import parse_daily_time

    config = load_config(args.config)
    queue = _build_queue(config)
    queue.init_db()
    registry, _ = _build_media_service(config)
    st = SchedulerState(queue, timezone=config.app.timezone,
                        lock_stale_seconds=config.scheduler.lock_stale_seconds)
    st.init_db()
    info = st.status()

    quota = DailyQuota.from_config(config)
    counters = compute_daily_counters(queue, quota, day=now_iso(config.app.timezone)[:10],
                                      media_registry=registry,
                                      publish_daily_cap=config.limits.publish_daily_cap)
    hour, minute = parse_daily_time(config.scheduler.daily_time)
    plan = {
        "daily_time": f"{hour:02d}:{minute:02d}",
        "timezone": config.app.timezone,
        "collect_enabled": config.scheduler.collect_enabled,
        "collect_interval_minutes": config.scheduler.collect_interval_minutes,
        "max_model_calls_per_run": config.scheduler.max_model_calls_per_run,
        "scheduler_enabled_in_config": config.scheduler.enabled,
    }
    payload = {"scheduler": info, "plan": plan, "counters": counters.to_dict(),
               "queue": queue.stats()}
    registry.close()
    queue.close()

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK

    _print("调度器状态", [
        ["运行状态", info["status"], "RUNNING=有实例在跑 / STOPPED=未运行"],
        ["实例", info["owner"] or "（无）", f"pid={info['pid'] or '-'} 存活={info['pid_alive']}"],
        ["心跳", str(info["heartbeat_age_seconds"]), f"超过 {info['lock_stale_seconds']}s 视为失效"],
        ["停止请求", str(info["stop_requested"]), "为 True 时守护进程会优雅退出"],
        ["上次运行", info["last_run_at"] or "（无）", f"run_id={info['last_run_id'] or '-'} 状态={info['last_run_status'] or '-'}"],
        ["运行次数", str(info["run_count"]), ""],
    ], ["项目", "值", "说明"])
    _print("计划", [
        ["每日执行时刻", plan["daily_time"], f"时区 {plan['timezone']}"],
        ["下次执行", info.get("next_daily_run_at") or "（调度未启动，启动后由守护进程写入）", ""],
        ["独立高频采集", ("每 %d 分钟" % plan["collect_interval_minutes"]) if plan["collect_enabled"] else "已关闭", ""],
        ["单次模型预算", str(plan["max_model_calls_per_run"]), "达到上限即停止"],
    ], ["项目", "值", "说明"])
    from .writer import ARTICLE, MICRO_POST, VIDEO

    quota_rows = [
        [c, str(counters.quota.for_type(c)), str(counters.generated(c)),
         str(counters.deficit(c)),
         str(counters.quality_ok_by_type.get(c, 0)),
         str(counters.publishable_by_type.get(c, 0))]
        for c in (ARTICLE, MICRO_POST, VIDEO)
    ]
    quota_rows.append(["合计", str(counters.quota.total), str(counters.generated_total),
                       str(counters.total_deficit),
                       str(counters.quality_passed), str(counters.publish_candidates)])
    # 「已生成 / 质量通过 / 可发布」三列并排，避免把"已生成"读成"能发了"
    print(f"调度生成总量上限：{counters.quota.generation_cap}；"
          f"剩余生成准入：{counters.generation_admission_remaining}")
    _print("当日配额完成情况", quota_rows,
           ["内容类型", "目标", "已生成", "缺口", "质量通过", "可发布"])
    print(f"\n当日已采集热点：{counters.collected_hotspots}    "
          f"模型调用：{counters.model_calls}（失败 {counters.model_call_failed}）    "
          f"生成成功：{counters.generated_total}")
    print(f"质量通过：{counters.quality_passed}    内容质量拦截：{counters.quality_blocked}"
          + (f"（{'、'.join(f'{k}×{v}' for k, v in counters.blocked_by_code.items())}）"
             if counters.blocked_by_code else ""))
    print(f"素材：今日登记 {counters.media_registered} / 可用 {counters.media_checked_ok}"
          f" / 今日授权阻塞 {counters.media_blocked} / 全库存量 {counters.media_rights_pool}")
    print(f"可进入发布流程：{counters.publish_candidates}    "
          f"发布待核实(UNKNOWN)：{counters.publish_unknown}")
    print(f"真实发布：{counters.published_today} / 硬上限 {counters.publish_daily_cap}"
          f"（剩余 {counters.publish_cap_remaining}）    "
          f"发布通道：{counters.publish_channel}")
    if info["status"] != "RUNNING":
        print("\nWindows 启动/停止提示：")
        print("  启动：python main.py scheduler start          # 后台运行")
        print("        python main.py scheduler start --foreground   # 前台运行，Ctrl+C 退出")
        print("  停止：python main.py scheduler stop")
        print("  日志：logs/scheduler.log")
    return EXIT_OK


def cmd_scheduler_run_once(args: argparse.Namespace) -> int:
    """手动执行一次受控 dry_run（不发布）。"""
    config = load_config(args.config)
    refused = _refuse_if_scheduler_disabled(config, "拒绝执行一次调度。")
    if refused is not None:
        return refused
    from .writer.model_client import ModelNotConfigured

    setup_logging(config.app.log_level, force=True)

    if args.mode != "dry_run" and not args.allow_publish:
        print("拒绝执行：scheduler run-once 目前只允许 --mode dry_run。", file=sys.stderr)
        return EXIT_ERROR
    if not config.is_dry_run and not args.allow_publish:
        print("拒绝执行：配置为 publish 模式，阶段 3.5 只允许 dry_run。", file=sys.stderr)
        return EXIT_ERROR

    try:
        runner, queue, registry, client = _build_runner(config)
    except ModelNotConfigured as exc:
        print(f"模型不可用（BLOCKED）：{exc}", file=sys.stderr)
        print("请设置环境变量 TTAUTO_LLM_API_KEY，或确保本机模型配置可读。", file=sys.stderr)
        return EXIT_ERROR

    spec = client.spec
    # --json 模式下横幅必须走 stderr，保证 stdout 是「纯 JSON」可直接 json.loads
    print("模型：" + json.dumps(spec.safe, ensure_ascii=False),
          file=sys.stderr if args.json else sys.stdout)

    report = runner.run_once(
        mode=args.mode,
        collect=bool(args.collect),
        content_types=args.type,
        max_calls=args.max_calls,
        max_tasks=args.max_tasks,
        eligible_only=args.eligible_only,
        trigger="manual",
    )
    queue_stats = queue.stats()
    registry.close()
    queue.close()

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return EXIT_OK

    if report.aborted:
        print(f"\n本次运行中止：{report.abort_reason}", file=sys.stderr)
    _print("本次运行结果", [
        [o["content_type"], (o["task_id"] or "")[:8], o["final_status"] or "-",
         o["model_status"] or "-", str(o["latency_ms"]), (o["reason"] or "")[:56]]
        for o in report.outcomes
    ] or [["（无）", "", "", "", "", "本次没有需要生成的新内容"]],
        ["体裁", "任务", "最终状态", "模型状态", "耗时ms", "说明"])

    b = report.budget
    print(f"\n模型调用：{report.model_calls} 次（预算上限 {b.get('max_model_calls')}，"
          f"剩余 {b.get('remaining')}）")
    print(f"生成成功 {report.generated_ok} / 失败 {report.generated_failed}"
          f" / 复用已有文案 {report.generation_reused}")
    comp = report.quota_completion
    print("配额完成：" + "，".join(
        f"{k} {v['done']}/{v['target']}（缺 {v['deficit']}）" for k, v in comp.items()))
    print(f"素材可用 {report.media_available} / 授权阻塞 {report.media_blocked}")
    print(f"发布通道：{report.publish_channel}    真实发布："
          f"{'是' if report.real_publish_executed else '否'}（本阶段恒为 0）")
    print(f"队列：{queue_stats['total']} 条")
    for action in report.next_actions:
        print(f"建议：{action}")
    return EXIT_OK


def cmd_scheduler_start(args: argparse.Namespace) -> int:
    """启动定时调度：默认后台运行，`--foreground` 在前台运行。"""
    config = load_config(args.config)
    refused = _refuse_if_scheduler_disabled(config, "拒绝启动调度守护进程。")
    if refused is not None:
        return refused
    from .scheduler import SchedulerState
    from .writer.model_client import ModelNotConfigured

    setup_logging(config.app.log_level, force=True)

    queue = _build_queue(config)
    queue.init_db()
    st = SchedulerState(queue, timezone=config.app.timezone,
                        lock_stale_seconds=config.scheduler.lock_stale_seconds)
    st.init_db()
    info = st.status()
    queue.close()

    if info["running"] and not args.force:
        print(f"已有调度实例在运行（owner={info['owner']} pid={info['pid']}，"
              f"心跳 {info['heartbeat_age_seconds']}s 前）。", file=sys.stderr)
        print("如确认要强制接管，请加 --force（会覆盖现有实例的锁）。", file=sys.stderr)
        return EXIT_ERROR

    # 启动前先确认模型可用，避免后台进程起来就失败
    try:
        _runner, q_probe, registry, client = _build_runner(config)
        spec = client.spec.safe
        q_probe.close()
        registry.close()
    except ModelNotConfigured as exc:
        print(f"模型不可用（BLOCKED）：{exc}", file=sys.stderr)
        return EXIT_ERROR

    print("模型：" + json.dumps(spec, ensure_ascii=False))

    if args.foreground:
        from .scheduler import SchedulerDaemon

        runner, q2, registry2, _client = _build_runner(config)
        try:
            daemon = SchedulerDaemon(config, runner)
            plan = daemon.describe_plan()
            print(f"前台运行中：每日 {plan['daily_time']}（{plan['timezone']}）。"
                  f"按 Ctrl+C 退出。")
            return daemon.serve(force=args.force)
        finally:
            registry2.close()
            q2.close()

    # 后台：分离进程 + 日志重定向
    ensure_dir(LOGS_DIR)
    log_path = LOGS_DIR / "scheduler.log"
    cfg_arg = str(args.config or CONFIG_FILE)
    cmd = [sys.executable, str(PROJECT_ROOT / "main.py"), "scheduler", "serve",
           "--config", cfg_arg]
    if args.force:
        cmd.append("--force")
    creationflags = 0
    if os.name == "nt":  # pragma: no cover - 平台相关
        creationflags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                         | getattr(subprocess, "DETACHED_PROCESS", 0))
    logf = open(log_path, "a", encoding="utf-8")
    logf.write(f"\n===== 启动于 {now_iso(config.app.timezone)} =====\n")
    logf.flush()
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(PROJECT_ROOT), stdout=logf, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=creationflags, close_fds=True,
        )
    finally:
        logf.close()

    # Popen 的 pid 不一定等于「真正持锁的进程」：Windows 上 python 启动器可能再拉起
    # 一个子进程，`scheduler status`/`stop` 认的是后者。这里回读一次真实 pid，
    # 免得用户照着打印出来的 pid 去 taskkill 却杀错进程。
    real_pid, real_owner, started = proc.pid, "", False
    deadline = time.time() + 8
    while time.time() < deadline:
        time.sleep(0.5)
        if proc.poll() is not None:
            break
        q_chk = _build_queue(config)
        q_chk.init_db()
        st_chk = SchedulerState(q_chk, timezone=config.app.timezone,
                               lock_stale_seconds=config.scheduler.lock_stale_seconds)
        st_chk.init_db()
        info_chk = st_chk.status()
        q_chk.close()
        if info_chk["running"]:
            real_pid, real_owner, started = (info_chk["pid"] or proc.pid,
                                             info_chk["owner"] or "", True)
            break

    if not started and proc.poll() is not None:
        print(f"后台进程已退出（返回码 {proc.returncode}），调度未启动。", file=sys.stderr)
        print(f"请查看日志排查：{log_path}", file=sys.stderr)
        return EXIT_ERROR

    print(f"已在后台启动调度进程 pid={real_pid}"
          + (f" owner={real_owner}" if real_owner else "")
          + f"（时区 {config.app.timezone}）。")
    print(f"日志文件：{log_path}")
    print("查看状态：python main.py scheduler status")
    print("停止运行：python main.py scheduler stop")
    return EXIT_OK


def cmd_scheduler_stop(args: argparse.Namespace) -> int:
    """请求指定实例优雅退出；未核实停止时保留实例锁。"""
    from .scheduler import SchedulerState

    config = load_config(args.config)
    queue = _build_queue(config)
    try:
        queue.init_db()
        st = SchedulerState(queue, timezone=config.app.timezone,
                            lock_stale_seconds=config.scheduler.lock_stale_seconds)
        st.init_db()
        info = st.get_all()
        owner = info.get("owner") or ""
        status = info.get("status", "STOPPED")
        if status == "STOPPED" and not owner and not info.get("pid"):
            print("调度器当前未在运行。")
            return EXIT_OK
        if status != "RUNNING" or not owner:
            print("调度状态不一致，保留实例锁，需人工核查。", file=sys.stderr)
            return EXIT_ERROR
        print(f"请求停止调度实例 owner={owner} pid={info.get('pid')} ...")
        if not st.request_stop(by=f"cli-pid-{os.getpid()}", expected_owner=owner):
            print("实例已变化，取消停止请求。", file=sys.stderr)
            return EXIT_ERROR

        deadline = time.monotonic() + max(1, int(args.timeout))
        while True:
            current = st.get_all()
            if current.get("status") == "STOPPED" and not current.get("owner") and not current.get("pid"):
                print("调度实例锁已释放，停止状态已确认。")
                return EXIT_OK
            if current.get("status") != "RUNNING" or current.get("owner") != owner:
                print("实例已变化或状态不一致，停止结果未确认。", file=sys.stderr)
                return EXIT_ERROR
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))

        if args.force:
            print("等待超时：进程身份与退出无法安全核实，拒绝自动强杀及释放锁。", file=sys.stderr)
        else:
            print("等待超时，停止结果未确认，保留实例锁。", file=sys.stderr)
        return EXIT_ERROR
    finally:
        queue.close()


def cmd_scheduler_serve(args: argparse.Namespace) -> int:
    """内部命令：真正运行 APScheduler 阻塞循环（由 start 在后台调用，也可前台运行）。"""
    config = load_config(args.config)
    refused = _refuse_if_scheduler_disabled(config, "拒绝启动调度循环。")
    if refused is not None:
        return refused
    from .scheduler import SchedulerDaemon
    from .writer.model_client import ModelNotConfigured

    setup_logging(config.app.log_level, to_file=True, force=True)
    try:
        runner, queue, registry, _client = _build_runner(config)
    except ModelNotConfigured as exc:
        print(f"模型不可用（BLOCKED），调度不启动：{exc}", file=sys.stderr)
        return EXIT_ERROR
    try:
        daemon = SchedulerDaemon(config, runner)
        return daemon.serve(force=bool(getattr(args, "force", False)))
    finally:
        registry.close()
        queue.close()


# ------------------------------------------------------------------ status
def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    q = _build_queue(config)
    q.init_db()
    stats = q.stats()
    q.close()
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return EXIT_OK
    _print("任务队列状态", [[k, str(v)] for k, v in stats["by_status"].items()],
           ["状态", "数量"])
    print(f"\n任务总数：{stats['total']}    数据库：{stats['db_path']}")
    return EXIT_OK


# ------------------------------------------------------------------ select
def cmd_select(args: argparse.Namespace) -> int:
    """V4.0 Phase 1：从 COLLECTED 候选里按热度/时效/多源/价值打分，挑 Top N。

    默认**只读**：只打印排序结果，不改变任何任务状态。
    加 ``--commit`` 才把选中的任务从 COLLECTED 流转到 SELECTED（状态机已允许）。
    评分只依赖采集器原始字段（热度/排名/采集时间/来源），不用模型打分。
    """
    config = load_config(args.config)
    q = _build_queue(config)
    q.init_db()

    from .queue import status as st
    tasks = q.list_tasks(status=st.COLLECTED, limit=args.limit,
                         order="created_at DESC, rowid DESC")
    if not tasks:
        print("当前没有 COLLECTED 状态的候选任务。先执行 `python main.py run` 采集。",
              file=sys.stderr)
        q.close()
        return EXIT_ERROR

    from content_quality.hot_selector import rank_candidates
    from .config import adapter_key_by_name
    from .queue import topic_review

    lookup = adapter_key_by_name(config)

    # ---- V4.1.2 / F-01：先过选题安全审核，再排序 ----
    # 审核结论会写进 topic_reviews，并绑定 task_id / 内容指纹 / 规则版本 / 检查时间。
    # 没通过的候选**不进入排序**，也因此不可能被 --commit 带走。
    approved: list = []
    blocked_rows = []
    for task in tasks:
        record = topic_review.ensure(q, task, config=config, lookup=lookup)
        try:
            if not record.get("passed"):
                raise topic_review.TopicReviewBlocked(
                    task.task_id, "选题审核未通过", record)
            # V4.1.4-R03.1：排序前也过一遍证据闸门。
            # 否则会出现"能进排序列表、--commit 时被拦"的口径分裂——
            # 排序结果会被当成"可选清单"，而其中一部分根本提交不了。
            topic_review.require_pass(q, task)
            approved.append(task)
        except topic_review.TopicReviewBlocked as exc:
            rec = exc.record or record
            blocked_rows.append([
                task.task_id[:8],
                (task.title or "")[:36],
                topic_review.summary_line(rec)[:60],
            ])

    topics = [_cq_topic_from_task(t, lookup) for t in approved]
    scored = rank_candidates(topics, top_n=args.top_n)

    rows = []
    for c in scored:
        rows.append([
            c.task_id,
            (c.title or "")[:40],
            c.source or "",
            f"{c.score:.3f}",
            str(c.rank) if c.rank is not None else "-",
            str(int(c.hot_value)) if c.hot_value is not None else "-",
            "; ".join(c.reasons)[:60],
        ])
    _print(f"热点筛选 Top {len(scored)}（候选 {len(tasks)} 条，"
           f"选题审核通过 {len(approved)} 条）", rows,
           ["task_id", "标题", "来源", "得分", "排名", "热度", "理由"])

    if blocked_rows:
        _print(f"选题审核未通过 {len(blocked_rows)} 条（不参与排序，不可能被提交）",
               blocked_rows[:30], ["task_id", "标题", "审核结论"])

    if args.json:
        print(json.dumps({"candidates": len(tasks),
                          "topic_review_passed": len(approved),
                          "topic_review_blocked": len(blocked_rows),
                          "selected": [c.to_dict() for c in scored]},
                         ensure_ascii=False, indent=2))

    if args.commit:
        committed = 0
        for c in scored:
            if not c.task_id:
                continue
            task = q.get_task(c.task_id)
            try:
                # update_status 内部还有一道守卫；这里显式再确认一次，
                # 避免"排序列表被替换"之类的意外把未审任务带过去。
                topic_review.require_pass(q, task)
                q.update_status(c.task_id, st.SELECTED)
                committed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  流转 {c.task_id} 失败：{exc}", file=sys.stderr)
        print(f"\n已提交 {committed} 条 COLLECTED → SELECTED。")
        if blocked_rows:
            print(f"另有 {len(blocked_rows)} 条因选题审核未通过而未提交。")
    else:
        print("\n（只读模式）加 --commit 才会把选中任务流转为 SELECTED。"
              "提交前必须通过选题安全审核。")

    q.close()
    return EXIT_OK


# ------------------------------------------------------------------ report
def cmd_report(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if not args.latest:
        # 非 --latest 会写 reports/status-*.md/.json：未授权则在任何副作用之前拒绝。
        _assert_queue_write_allowed(config, what="写状态报告（report）")
    q = _build_queue(config)
    q.init_db()
    stats = q.stats()
    q.close()

    if args.latest:
        from .reports import latest_report

        path = latest_report()
        if path is None:
            print("暂无采集/生成报告", file=sys.stderr)
            return EXIT_ERROR
        print(path.read_text(encoding="utf-8"))
        return EXIT_OK

    text = render_status_report(config, stats)
    ensure_dir(REPORTS_DIR)
    out = REPORTS_DIR / f"status-{now().strftime('%Y%m%d-%H%M%S')}.md"
    out.write_text(text, encoding="utf-8")
    write_json(out.with_suffix(".json"), stats)
    print(text)
    print(f"报告已写入：{out}")
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    """逐条复用已有可信复核，生成独立的本地草稿批次。"""
    from contextlib import ExitStack
    from content_quality import AuditRecorder, ReleaseGate
    from .drafts import export_ready_drafts
    from .paths import resolve_project_path

    config = load_config(args.config)
    _assert_queue_write_allowed(config, what="导出草稿（export）")
    with ExitStack() as stack:
        queue = _build_queue(config)
        stack.callback(queue.close)
        queue.init_db()
        registry, _ = _build_media_service(config)
        stack.callback(registry.close)
        recorder = AuditRecorder(resolve_project_path(config.quality.audit_dir),
                                 timezone=config.app.timezone)
        gate = ReleaseGate(recorder, timezone=config.app.timezone, task_queue=queue,
                           media_registry=registry, require_media_types=config.media.require_media_for,
                           publish_daily_cap=config.limits.publish_daily_cap)
        result = export_ready_drafts(
            queue, args.out, gate=gate, content_types=args.type or None, limit=args.limit,
        )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_OK if result["count"] else EXIT_ERROR

    print(f"已导出 {result['count']} 份草稿 → {result['out_dir']}")
    for item in result["items"]:
        print(f"  [{item['content_type']}] {item['task_id'][:8]}  {item['title']}")
        print(f"      {item['path']}")
    if result["skipped"]:
        print(f"跳过 {len(result['skipped'])} 条（详见清单中的复核结果）")
    print(f"清单：{result['index']}")
    if result["manifest"]:
        print(f"草稿版本清单：{result['manifest']}")
    print("注意：这些是**草稿**，未提交到任何平台；本次没有执行发布。")
    return EXIT_OK if result["count"] else EXIT_ERROR


def cmd_channels(args: argparse.Namespace) -> int:
    """逐体裁核验发布通道（纯本地静态核验，不发任何网络请求）。

    对应总执行指令 §十：文章 / 微头条 / 视频必须分别验证，不能用一类的结论
    去推断另一类；没有平台回执就不得把本地 READY 说成已发布。
    """
    from .paths import PROJECT_ROOT, REPORTS_DIR
    from .publisher.channels import check_channels, render_channels_markdown

    config = load_config(args.config)
    if args.write_report:
        # --write-report 会写 reports/PUBLISH_CHANNELS.md：未授权则在任何副作用之前拒绝。
        _assert_queue_write_allowed(config, what="写通道核验报告（channels --write-report）")
    queue = _build_queue(config)
    queue.init_db()
    try:
        report = check_channels(
            config, queue=queue, project_dir=PROJECT_ROOT,
            timezone=config.app.timezone,
        )
    finally:
        queue.close()

    if args.write_report:
        ensure_dir(REPORTS_DIR)
        out = REPORTS_DIR / "PUBLISH_CHANNELS.md"
        out.write_text(render_channels_markdown(report), encoding="utf-8")
    else:
        out = None

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return EXIT_OK

    print(f"发布通道核验（{report.checked_at}，{report.timezone}）")
    print(f"运行模式：{'dry_run' if report.dry_run else 'publish'}"
          f"  真实发布器 enabled={report.real_publisher_enabled}")
    print("")
    print(f"{'体裁':<12}{'状态':<14}{'会话':<6}{'本地READY':<11}{'真实发布':<9}通道")
    for c in report.channels:
        print(f"{c.content_type:<12}{c.status:<14}"
              f"{'有' if c.session_present else '无':<6}"
              f"{c.ready_count:<11}{c.published_today:<9}{c.channel}")
    print("")
    for c in report.channels:
        if not c.blockers:
            continue
        print(f"[{c.content_type}] 阻塞：")
        for b in c.blockers:
            print(f"  - {b}")
    print("")
    print("人工路径：" + report.channels[0].manual_fallback.split("（")[0] + "（各体裁分别 --type）")
    print("提醒：READY ≠ 已发布；真实发布数只认平台回执。")
    if out:
        print(f"报告已写入：{out}")
    return EXIT_OK


def cmd_digest(args: argparse.Namespace) -> int:
    """生成一屏能看完的运营摘要（只读，用于手机查看/每日汇报）。

    本命令不联网、不改状态；``--push`` 才会向配置的 webhook 发出站推送，
    且默认配置里 ``notify.enabled=false``，所以不会偷偷外发数据。
    """
    from .notify import (
        build_digest, push_webhook, render_digest_markdown, render_digest_text,
    )
    from .scheduler import SchedulerState

    config = load_config(args.config)
    if args.push:
        # 前移已有 notify.enabled 守门：关闭时在建库/写文件/推送之前拒绝，不再先生成再跳过。
        notify_cfg = getattr(config, "notify", None)
        if not (bool(getattr(notify_cfg, "enabled", False)) if notify_cfg is not None else False):
            print("notify.enabled=false，拒绝推送摘要（digest --push）。", file=sys.stderr)
            return EXIT_ERROR
        _assert_queue_write_allowed(config, what="推送摘要（digest --push）")
    if args.out:
        # --out（默认 DIGEST.md）会写 reports/<out>：未授权则在建库/生成/写文件之前拒绝。
        # 纯 stdout 只读用法：--out ""（不写文件）。
        _assert_queue_write_allowed(config, what="写摘要文件（digest --out）")
    queue = _build_queue(config)
    queue.init_db()
    registry, _ = _build_media_service(config)

    state = SchedulerState(queue, timezone=config.app.timezone,
                           lock_stale_seconds=config.scheduler.lock_stale_seconds)
    state.init_db()

    digest = build_digest(
        config, queue, scheduler_state=state, media_registry=registry,
        timezone=config.app.timezone,
    )
    text = render_digest_text(digest)
    md = render_digest_markdown(digest)
    registry.close()
    queue.close()

    if args.out:
        ensure_dir(REPORTS_DIR)
        out = REPORTS_DIR / args.out
        out.write_text(md, encoding="utf-8")
    else:
        out = None

    push_result = None
    if args.push:
        push_result = push_webhook(config, text)

    if args.json:
        payload = digest.to_dict()
        if push_result is not None:
            payload["push"] = push_result
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK

    if args.markdown:
        print(md)
    else:
        print(text)

    if push_result is not None:
        if push_result.get("ok"):
            print("\n[推送] 已发送")
        elif push_result.get("skipped"):
            print(f"\n[推送] 已跳过：{push_result.get('reason')}")
        else:
            print(f"\n[推送] 失败：{push_result.get('reason')}")
        if not push_result.get("ok"):
            return EXIT_ERROR
    if out:
        print(f"\nMarkdown 版已写入：{out}")
    return EXIT_OK


# -------------------------------------------------------------------- main
# --------------------------------------------------------------- cq (V3.2)
def _find_task(queue, task_id: str):
    """按完整 ID 或前缀找任务（人工复核时通常只记得前 8 位）。"""
    tid = str(task_id or "").strip()
    if not tid:
        return None
    exact = queue.get_task(tid)
    if exact is not None:
        return exact
    for task in queue.list_tasks(limit=10000):
        if str(task.task_id).startswith(tid):
            return task
    return None


def _cq_topic_from_task(task, adapter_lookup=None) -> dict:
    payload = getattr(task, "payload", None) or {}
    adapter_key = str(payload.get("adapter_key") or "")
    if not adapter_key and adapter_lookup:
        adapter_key = str(adapter_lookup.get(getattr(task, "source", None)) or "")
    return {
        "task_id": task.task_id,
        "trend_id": getattr(task, "trend_id", None),
        "title": getattr(task, "title", None),
        "source": getattr(task, "source", None),
        "adapter_key": adapter_key,
        "source_url": getattr(task, "source_url", None),
        "hot_value": payload.get("hot_value"),
        "rank": payload.get("rank"),
        "collected_at": payload.get("collected_at"),
        "extra": payload.get("extra") or {},
    }


def _build_vision_backend() -> Any:
    """D-052 第 2 项：视觉后端仅在已配置时构建；构建异常按未配置处理（维持原 FAIL_CLOSED）。"""
    try:
        from .media.ark_vision import build_vision_backend
        return build_vision_backend()
    except Exception:  # noqa: BLE001
        return None


def _cq_review_extra(draft: Any, asset_error: str = "") -> dict:
    """D-051 第 1 项：cq review 的 ReviewContext.extra。

    成稿后处理（``apply_explicit_ai_label``）把 ``ai_label_applied`` 写在稿件 extra 里；
    policy_checker 只读 ``ctx.extra["ai_label_applied"]``。此前 cq review 不传，审核记录恒为
    false。这里**只透传严格为 True 的布尔值**；正文是否真有固定标识仍由 policy_checker
    （``_ai_label_in_text``）与闸门显式标识检查独立核验，不因 extra 自报而放行。
    """
    extra: dict = {}
    if asset_error:
        extra["asset_load_error"] = asset_error
    if (getattr(draft, "extra", None) or {}).get("ai_label_applied") is True:
        extra["ai_label_applied"] = True
    return extra


def _cq_select_assets(records: Any, task: Any, draft: Any = None) -> tuple:
    """D-059 第 2 项：复审只看未被替换（superseded）的素材，并核对稿件当前引用的每一张素材。

    当前引用取任务 payload，正文部分以本次复审的稿件为准（稿件 extra 里的 AI 配图引用）。
    返回（参与复审的素材, 引用问题清单）；问题清单由 media_checker 记 MEDIA_REFERENCE_INVALID（BLOCKING）。
    """
    from .media.supersede import select_assets

    payload = dict(getattr(task, "payload", None) or {})
    to_dict = getattr(draft, "to_dict", None)
    if callable(to_dict):
        try:
            payload["content"] = to_dict()
        except Exception:  # noqa: BLE001
            pass
    return select_assets(list(records or []), payload)


def _cq_extra_with_refs(extra: dict, problems: Any) -> dict:
    if problems:
        extra = dict(extra)
        extra["media_reference_problems"] = list(problems)
    return extra


def _cq_review_topic(task, adapter_lookup=None) -> dict:
    """``cq review`` 交给审核编排器的选题：与流水线**同一个** ``topic_from_task``。

    D-048：旧实现用 :func:`_cq_topic_from_task`，它不透传 ``news`` 与
    ``merged_sources``，fact_checker 拿不到已批准来源的正文
    （``evidence_policy.reason == "no_news_block"``），于是正文里逐字存在的数字与
    引语被判 FACT_NUMBER_UNVERIFIED / FACT_FAKE_QUOTE，与流水线内 C2、C3 口径分叉。
    现在复用流水线的选题构造，白名单与正文证据（D-045/D-046）三层同源；
    来源是否获批、正文是否可作证据仍由 ``source_registry`` 判定，没有放宽。
    ``_cq_topic_from_task`` 保留给热点筛选（排序口径不在本次范围）。
    """
    from .pipeline import topic_from_task
    return topic_from_task(task, adapter_lookup=adapter_lookup)


def _today(tz_name: str) -> str:
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


def _collect_review_records(recorder, day: str):
    """读当天（按 ``review_time`` 的日期部分）的全部审核记录。

    **按文件内容过滤，不按目录名猜** —— 记录里自带 review_time，
    这才是"哪天审的"的唯一依据。
    """
    out = []
    root = getattr(recorder, "root", None)
    if root is None or not root.is_dir():
        return out
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        history = recorder.history(folder.name)
        for rec in history:
            if str(rec.get("review_time") or "").startswith(day):
                out.append(rec)
    return out


def _daily_db_counters(config, day: str):
    """从任务库/发布台账取"当天生成数"与"当天真实发布数"。

    取不到时返回 ``(None, None)`` —— 报表会显示 NOT_TRACKED，
    而不是编一个 0 出来。
    """
    import sqlite3

    db_path = getattr(getattr(config, "database", None), "path", "") or "data/tasks.db"
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except Exception:
        return None, None
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM tasks WHERE substr(created_at,1,10)=? "
            "AND payload_json LIKE '%\"body\"%'", (day,)).fetchone()[0]
        published = con.execute(
            "SELECT COUNT(*) FROM publish_ledger WHERE substr(day,1,10)=?",
            (day,)).fetchone()[0]
        return int(total), int(published)
    except Exception:
        return None, None
    finally:
        con.close()


def cmd_cq(args: argparse.Namespace) -> int:
    """V3.2 审核中心：review / gate / audit / rules。默认只读。"""
    import json as _json

    from content_quality import (
        AuditRecorder,
        ReleaseGate,
        ReviewOrchestrator,
        default_ruleset,
    )
    from content_quality.models import ReviewContext, compute_content_hash
    from content_quality.models import draft_from_dict
    from content_quality.orchestrator import resolve_content_type
    from .paths import resolve_project_path

    config = load_config(args.config)
    setup_logging(config.app.log_level, to_file=False, force=True)

    qual = getattr(config, "quality", None)
    audit_dir = resolve_project_path(
        getattr(qual, "audit_dir", "data/review") if qual else "data/review")
    recorder = AuditRecorder(audit_dir, timezone=config.app.timezone)
    action = getattr(args, "cq_action", "audit")

    # ---- audit：只读统计 ----
    if action == "audit":
        stats = recorder.stats()
        rows = [[k, str(v)] for k, v in stats.items()]
        if getattr(args, "json", False):
            print(_json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            _print("V3.2 审核审计", rows, ["项", "值"])
        return EXIT_OK

    # ---- daily：§16 每日质量日报（只读） ----
    if action == "daily":
        from content_quality.quality_metrics import build_daily_report

        day = str(getattr(args, "day", "") or "") or _today(config.app.timezone)
        records = _collect_review_records(recorder, day)
        total_contents, published_count = _daily_db_counters(config, day)
        report = build_daily_report(
            records, day=day,
            total_contents=total_contents, published_count=published_count)

        if getattr(args, "json", False):
            print(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            rows = [[m.label, m.render(), m.status, m.note] for m in report.metrics]
            _print(f"内容审核质量日报 {day}", rows, ["指标", "数值", "状态", "说明"])
            if report.notes:
                print()
                for n in report.notes:
                    print(f"· {n}")

        if getattr(args, "write", False):
            out_dir = resolve_project_path("reports")
            out_dir.mkdir(parents=True, exist_ok=True)
            md = out_dir / f"quality-{day}.md"
            js = out_dir / f"quality-{day}.json"
            md.write_text(report.to_markdown(), encoding="utf-8")
            js.write_text(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
                          encoding="utf-8")
            print(f"\n已写入：{md}\n        {js}")
        return EXIT_OK

    # ---- rules：规则库清单 ----
    if action == "rules":
        rs = default_ruleset()
        payload = rs.to_dict()
        if getattr(args, "json", False):
            print(_json.dumps(payload, ensure_ascii=False, indent=2))
            return EXIT_OK
        rows = [[r["rule_id"], r["category_label"], r["disposition"],
                 r["effective_at"], r["version"]] for r in payload["rules"]]
        _print(f"合规规则库 v{payload['version']}（{payload['rule_count']} 条）",
               rows, ["规则", "类别", "处置", "生效日期", "版本"])
        print("\n注意：规则来源为法规名称+施行日期；source_url 未经联网核对，"
              "标为 source_verified=false。")
        return EXIT_OK

    # ---- review / gate：需要具体任务 ----
    queue = _build_queue(config)
    queue.init_db()
    task = _find_task(queue, getattr(args, "task_id", ""))
    if task is None:
        print(f"找不到任务：{args.task_id}", file=sys.stderr)
        return EXIT_ERROR

    payload = getattr(task, "payload", None) or {}
    content = payload.get("content") or {}
    if not content:
        print(f"任务 {task.task_id[:8]} 还没有正文（payload.content 为空），无法审核",
              file=sys.stderr)
        return EXIT_ERROR

    content_type = resolve_content_type(task) or "article"
    draft = draft_from_dict(content)
    sha = compute_content_hash(draft)

    if action == "gate":
        # V3.3.1（B-027）：改为**唯一可信路径**——闸门自己去读任务状态、审核记录、
        # 素材授权，本命令不再手工拼入参。
        # 为什么删掉原来那段手工推导：它虽然读的是库里的 task.status（诚实），
        # 但同一套推导在发布器里是另一份实现，而且那份用了 payload 自报值。
        # 两份实现迟早会分叉，分叉的那一天就是"CLI 说能发、发布器发了别的东西"。
        registry, _svc = _build_media_service(config)
        try:
            gate = ReleaseGate(
                recorder, timezone=config.app.timezone,
                task_queue=queue, media_registry=registry,
                require_media_types=tuple(
                    getattr(config.media, "require_media_for", ()) or ()),
                publish_daily_cap=int(
                    getattr(config.limits, "publish_daily_cap", 10)),
            )
            result = gate.check_by_task_id(task.task_id, draft=draft)
        finally:
            registry.close()
        if getattr(args, "json", False):
            print(_json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        else:
            rows = [[c.name, "通过" if c.ok else "拒绝", c.detail] for c in result.checks]
            _print(f"放行闸门 {task.task_id[:8]} → {'允许' if result.ok else '拒绝'}"
                   f"（trusted={result.trusted}）",
                   rows, ["检查项", "结果", "说明"])
            if result.assets:
                print("\n参与判定的素材：")
                for a in result.assets:
                    print(f"  - {a.get('asset_id','')[:8]}… {a.get('media_type','')} "
                          f"rights={a.get('rights_status','')} "
                          f"publish_candidate={a.get('publish_candidate')}")
            if result.reasons:
                print("\n拒绝原因：")
                for r in result.reasons:
                    print(f"  - {r}")
        return EXIT_OK if result.ok else EXIT_ERROR

    # review
    orch = ReviewOrchestrator(
        config=qual.to_review_config() if qual else None,
        recorder=recorder,
        timezone=config.app.timezone,
    )
    # 素材：从登记表按 trend_id 取（取不到就如实报"没有素材"）
    assets: list = []
    requires_media = False
    asset_error = ""
    ref_problems: list = []
    try:
        registry, media_service = _build_media_service(config)
        try:
            requires_media = bool(media_service.requires_media(content_type))
            # 与闸门对齐：media_key = trend_id or task_id（新闻稿 trend_id 常为空）
            from .media.illustrate_promote import media_key_of
            media_key = media_key_of(task)
            if media_key:
                assets = list(registry.list_by_trend(media_key))
            assets, ref_problems = _cq_select_assets(assets, task, draft)
        finally:
            registry.close()
    except Exception as exc:
        # 素材库读不出来时，**不能默认成"这体裁不需要素材"**（那会把素材审核整段跳过）。
        # 按体裁硬规则兜底：article/video 一律仍需素材，交给 media_checker 报缺素材。
        requires_media = content_type in ("article", "video")
        asset_error = f"{type(exc).__name__}: {exc}"
        print(f"（素材库读取失败，{content_type} 按仍需素材处理：{asset_error}）",
              file=sys.stderr)

    ctx = ReviewContext(
        content_id=task.task_id,
        content_type=content_type,
        version=1,
        draft=draft,
        # D-048：与流水线同一个选题构造（含 news / merged_sources）
        topic=_cq_review_topic(task, adapter_key_by_name(config)),
        generation=payload.get("generation") or {},
        assets=assets,
        media_required=requires_media,
        media_ready=bool((payload.get("media_readiness") or {}).get("candidate_asset_ids")),
        mode=str(config.app.mode),
        timezone=config.app.timezone,
        requires_image=content_type == "article",
        requires_video=content_type == "video",
        extra=_cq_extra_with_refs(_cq_review_extra(draft, asset_error), ref_problems),
        now=str(getattr(args, "now", "") or "").strip(),
        # D-052 第 2 项：视觉后端仅在已配置时注入；未配置维持原 FAIL_CLOSED
        vision=_build_vision_backend(),
    )
    out = orch.review(ctx)

    if getattr(args, "json", False):
        print(_json.dumps(out.to_dict(), ensure_ascii=False, indent=2))
        return EXIT_OK

    rows = [[name, res.status,
             "、".join(f"{f.code}({f.severity})" for f in res.findings[:3])]
            for name, res in out.checks.items()]
    _print(f"审核 {task.task_id[:8]}（{content_type}）→ {out.decision.decision}", rows,
           ["检查器", "状态", "主要发现"])
    print(f"\n质量分：{out.score.total if out.score else 0} "
          f"（{out.score.band if out.score else '-'}）")
    print(f"内容版本：v{out.version}｜SHA-256：{out.sha256[:16]}…")
    if out.audit_path:
        print(f"审核记录：{out.audit_path}")
    if out.record.blocking_reasons:
        # V4.2-A.4 / N-2：**全部**列出，不做 [:8] 截断。
        # 界面本身就是给人看的，藏掉的每一条都可能正是根因。
        print(f"\n拦截原因（共 {len(out.record.blocking_reasons)} 条）：")
        for r in out.record.blocking_reasons:
            print(f"  - {r}")
    print("\n提示：本命令只读，不改变任务状态；放行判定请用 `cq gate <task_id>`。")
    return EXIT_OK if out.releases else EXIT_ERROR


def cmd_illustrate_promote(args: argparse.Namespace) -> int:
    """补图晋级：只处理 QUALITY_PASSED 稿，按 task_id 登记 AI 自有图后重审，全部通过才进 READY。"""
    import json as _json

    from content_quality import AuditRecorder, ReviewOrchestrator
    from content_quality.models import ReviewContext
    from content_quality.orchestrator import resolve_content_type
    from .config import adapter_key_by_name
    from .media.ai_illustration import IllustrationService
    from .media.ark_image_generator import ArkImageGenerator
    from .media.illustrate_promote import promote_reuse_current, promote_task
    from .paths import resolve_project_path

    config = load_config(args.config)
    _assert_queue_write_allowed(config, what="补图晋级")
    setup_logging(config.app.log_level, force=True)

    queue = _build_queue(config)
    queue.init_db()
    registry, media_service = _build_media_service(config)

    # D-060 第 1 项：--reuse-current 不出图——不构造图像生成后端，只替换「出图」一步，
    # 其余校验（复审、AI 标识、素材授权、写库守门）与正常晋级同一套。
    reuse_current = bool(getattr(args, "reuse_current", False))
    # 本命令是显式补图入口：直接构造 Ark 后端（无密钥则生成步骤失败关闭）。
    illustrator = None if reuse_current else IllustrationService(ArkImageGenerator())

    qual = getattr(config, "quality", None)
    audit_dir = resolve_project_path(
        getattr(qual, "audit_dir", "data/review") if qual else "data/review")
    recorder = AuditRecorder(audit_dir, timezone=config.app.timezone)
    orch = ReviewOrchestrator(
        config=qual.to_review_config() if qual else None,
        recorder=recorder,
        timezone=config.app.timezone,
    )
    adapters = adapter_key_by_name(config)

    def review_fn(*, task_id, draft, topic, task):
        content_type = resolve_content_type(task) or str(getattr(task, "content_type", "") or "article")
        assets = []
        ref_problems: list = []
        try:
            key = str(getattr(task, "trend_id", "") or "") or str(task_id)
            if key:
                assets = list(registry.list_by_trend(key))
            assets, ref_problems = _cq_select_assets(assets, task, draft)
        except Exception:
            assets = []
        ctx = ReviewContext(
            content_id=task_id,
            content_type=content_type,
            version=1,
            draft=draft,
            topic=topic,
            generation=(getattr(task, "payload", None) or {}).get("generation") or {"is_ai": True},
            assets=assets,
            media_required=content_type in ("article", "video"),
            media_ready=bool(assets),
            mode=str(config.app.mode),
            timezone=config.app.timezone,
            requires_image=content_type == "article",
            requires_video=content_type == "video",
            extra=_cq_extra_with_refs(_cq_review_extra(draft), ref_problems),
            # D-052 第 2 项：视觉后端仅在已配置时注入；未配置维持原 FAIL_CLOSED
            vision=_build_vision_backend(),
        )
        return orch.review(ctx)

    ids = [str(x) for x in (getattr(args, "task_ids", None) or []) if str(x).strip()]
    if not ids:
        print("请给出至少一个 task_id。", file=sys.stderr)
        return EXIT_ERROR

    reports = []
    rc = EXIT_OK
    try:
        for tid in ids:
            task = queue.get_task(tid)
            if task is None:
                task = _find_task(queue, tid)
            if task is None:
                item = {"task_id": tid, "ok": False, "reason": "找不到任务", "status": ""}
                reports.append(item)
                rc = EXIT_ERROR
                if not getattr(args, "json", False):
                    print(f"{tid} 找不到任务", file=sys.stderr)
                continue
            topic = _cq_review_topic(task, adapters)
            if reuse_current:
                item = promote_reuse_current(
                    task=task, queue=queue, media_service=media_service,
                    review_fn=review_fn, topic=topic,
                    review_config=qual.to_review_config() if qual else None,
                    validate_fn=lambda *, task, draft, topic: _c3_errors(
                        config, queue, task, draft, topic),
                )
            else:
                item = promote_task(
                    task=task, queue=queue, media_service=media_service,
                    illustrator=illustrator, review_fn=review_fn,
                    timezone=config.app.timezone, topic=topic,
                    # D-060 第 4 项：新图先单独过证明校验与视觉审核，才标旧图、进合规链路
                    vision=_build_vision_backend(),
                    review_config=qual.to_review_config() if qual else None,
                )
            reports.append(item)
            if not item.get("ok"):
                rc = EXIT_ERROR
            if not getattr(args, "json", False):
                mark = "通过" if item.get("ok") else "未晋级"
                print(f"{item.get('task_id')} {mark} 状态={item.get('status')} {item.get('reason')}")
        if getattr(args, "json", False):
            print(_json.dumps({"results": reports}, ensure_ascii=False, indent=2))
    finally:
        queue.close()
        registry.close()
    return rc



def _c3_errors(config: Any, queue: Any, task: Any, draft: Any, topic: dict) -> list:
    """D-060 第 1 项：C3（``ttauto.validator.validate_generated_content``），与流水线同一调用与口径；
    素材类可延后项（MEDIA_NOT_READY / MEDIA_REQUIRED_MISSING）与流水线一样不计入，素材另由复审与
    evaluate_media 判定。返回错误清单（空 = 通过）。"""
    from .validator import validate_generated_content

    payload = getattr(task, "payload", None) or {}
    res = validate_generated_content(
        draft, topic or {}, payload.get("generation") or {},
        queue=queue, task_id=str(getattr(task, "task_id", "") or ""),
        readiness=None, requires_media=False,
        forbid_unverified_specifics=getattr(config.llm, "forbid_unverified_specifics", True),
    )
    deferrable = {"MEDIA_NOT_READY", "MEDIA_REQUIRED_MISSING"}
    return [f"{i.code}: {i.message}" for i in res.errors if i.code not in deferrable]


def cmd_media_supersede(args: argparse.Namespace) -> int:
    """D-059 第 2 项：对已有库，把同一素材键下未被稿件引用的旧 AI 图标为 superseded（幂等）。

    只在稿件当前引用的**每一张**素材都「已通过」（存在、未被替换、可发布候选、结构化授权与
    license_checker 通过、文件哈希一致、当前内容哈希的审核记录里视觉 VISION_OK）时才标。
    默认只报告（只读连接，不改库）；带 ``--apply`` 才写库，且须过 db_guard 写库守门，
    生产角色库一律拒绝（即使外部声明了生产写入）。
    D-059b 第 3 项：生产角色库连 dry run 也直接拒绝，且在**打开任何连接之前**拒绝——只读打开 WAL 库
    也会在库旁生成 -shm / -wal 文件。
    """
    import json as _json

    from content_quality import AuditRecorder
    from content_quality.models import compute_content_hash, draft_from_dict
    from . import db_guard
    from .media.illustrate_promote import media_key_of
    from .media.registry import LICENSE_COLUMNS, MediaAssetRecord, MediaRegistry
    from .media.supersede import plan_task
    from .paths import resolve_project_path
    from .queue.store import Task

    config = load_config(args.config)
    apply = bool(getattr(args, "apply", False))
    # D-059b 第 3 项：dry run 与 --apply 都先判角色，生产角色库在打开连接之前拒绝（不建 -wal / -shm）
    ident = db_guard.identity(config.db_path)
    if ident.role == db_guard.ROLE_PRODUCTION:
        mode = "--apply" if apply else "dry run"
        raise db_guard.DatabaseWriteRefused(
            f"拒绝 media-supersede（{mode}）：生产角色库一律不打开、不改：{ident.path}")
    if apply:
        _assert_queue_write_allowed(config, what="标记被替换旧图（media-supersede --apply）")

    ids = [str(x) for x in (getattr(args, "task_ids", None) or []) if str(x).strip()]
    if not ids:
        print("请给出至少一个 task_id。", file=sys.stderr)
        return EXIT_ERROR

    qual = getattr(config, "quality", None)
    review_config = qual.to_review_config() if qual else None
    recorder = AuditRecorder(resolve_project_path(
        getattr(qual, "audit_dir", "data/review") if qual else "data/review"),
        timezone=config.app.timezone)

    plans = []
    review_records: dict = {}
    conn = db_guard.open_readonly(config.db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(media_assets)")}
        license_columns = frozenset(c for c in LICENSE_COLUMNS if c in cols)
        for tid in ids:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if row is None:
                plans.append({"task_id": tid, "eligible": False, "reasons": ["找不到任务"],
                              "candidates": [], "by": ""})
                continue
            task = Task.from_row(row)
            key = media_key_of(task)
            payload = dict(task.payload or {})
            records = [MediaAssetRecord.from_row(r) for r in conn.execute(
                "SELECT * FROM media_assets WHERE trend_id = ? ORDER BY created_at ASC", (key,))]
            review_record = None
            try:
                content = payload.get("content") or {}
                if content:
                    review_record = recorder.latest_matching(
                        tid, compute_content_hash(draft_from_dict(content)))
            except Exception:  # noqa: BLE001
                review_record = None
            plan = plan_task(records, payload, review_record=review_record,
                             license_columns=license_columns, review_config=review_config)
            review_records[tid] = review_record
            plan["task_id"] = tid
            plan["media_key"] = key
            plans.append(plan)
    finally:
        conn.close()

    rc = EXIT_OK
    if apply:
        registry = MediaRegistry(
            config.db_path,
            busy_timeout_ms=config.database.busy_timeout_ms,
            journal_mode=config.database.journal_mode,
            timezone=config.app.timezone,
        )
        try:
            for plan in plans:
                plan["changed"] = []
                if plan.get("eligible") and plan.get("candidates"):
                    try:
                        # D-060 第 4 项：把新图的审核记录交给素材库，在写入事务内复核「已通过」
                        plan["changed"] = registry.supersede_assets(
                            plan["candidates"], by=plan["by"],
                            reason="D-059 media-supersede：稿件当前引用另一张已通过的图",
                            by_review_record=review_records.get(plan["task_id"]),
                            review_config=review_config)
                    except Exception as exc:  # noqa: BLE001
                        plan["error"] = f"{type(exc).__name__}: {exc}"
                        rc = EXIT_ERROR
        finally:
            registry.close()

    if getattr(args, "json", False):
        print(_json.dumps({"apply": apply, "results": plans}, ensure_ascii=False, indent=2))
    else:
        mode = "写库" if apply else "只报告（dry-run，未改库）"
        print(f"media-supersede：{mode}")
        for plan in plans:
            tid = plan.get("task_id", "")
            if not plan.get("eligible"):
                print(f"{tid} 不标记：" + "；".join(plan.get("reasons") or []))
                continue
            cands = plan.get("candidates") or []
            done = plan.get("changed") if apply else None
            print(f"{tid} 当前引用 {str(plan.get('by'))[:8]}（已通过）；待标 superseded："
                  + (", ".join(c[:8] for c in cands) or "无")
                  + ("" if done is None else f"；本次改动 {len(done)} 张"))
    return rc


def cmd_requeue_failed(args: argparse.Namespace) -> int:
    """D-063：受控重排 FAILED → SELECTED（只限模型/网络类失败、重过新鲜度门、次数上限、单事务审计）。
    不发布、不触发 Publisher/调度；写库前过 db_guard。"""
    import getpass
    import json as _json

    from .queue.requeue import RequeueRefused, RequeueTxnBroken, requeue_failed, resolve_max_requeues

    config = load_config(args.config)
    _assert_queue_write_allowed(config, what="受控重排（requeue-failed）")
    setup_logging(config.app.log_level, force=True)
    queue = _build_queue(config)
    queue.init_db()
    operator = (args.operator or "").strip()
    if not operator:
        try:
            operator = getpass.getuser()
        except Exception:  # noqa: BLE001
            operator = ""
    out = {"task_id": args.task, "ok": False, "code": "", "reason": "", "audit": None}
    try:
        entry = requeue_failed(queue, args.task, reason=args.reason, operator=operator,
                               now=args.now or None, max_requeues=resolve_max_requeues(config))
        out.update(ok=True, code="REQUEUED", reason="FAILED→SELECTED（未发布、未触发调度）", audit=entry)
    except RequeueRefused as exc:
        out.update(code=exc.code, reason=exc.reason + "；保持原状态，库未改")
    except RequeueTxnBroken as exc:      # D-063b B4：如实报告，不声称库未改/已回滚
        out.update(code=exc.code, reason=exc.reason)
    if args.json:
        print(_json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"{args.task}: {'已重排' if out['ok'] else '拒绝'} [{out['code']}] {out['reason']}")
    return 0 if out["ok"] else 1


def cmd_revise(args: argparse.Namespace) -> int:
    """D-052 第 3 项：只把审核标记为「推测当事实」的句子交给现有 LLM 客户端改写，
    其他句子逐字节不变；用 revision_round=1 重审至多 1 轮，全部通过才 QUALITY_PASSED→READY，
    否则不写库、保持原状态。"""
    import json as _json

    from content_quality import AuditRecorder, ReviewOrchestrator
    from content_quality.models import ReviewContext
    from content_quality.orchestrator import resolve_content_type
    from .config import adapter_key_by_name
    from .media.illustrate_promote import media_key_of
    from .paths import resolve_project_path
    from .writer.model_client import build_model_client
    from .writer.speculation_revise import revise_task

    config = load_config(args.config)
    _assert_queue_write_allowed(config, what="自动改稿")
    setup_logging(config.app.log_level, force=True)

    queue = _build_queue(config)
    queue.init_db()
    registry, _media_service = _build_media_service(config)

    try:
        client = build_model_client(config)
    except Exception as exc:  # noqa: BLE001 — 未配置模型即失败关闭
        client = None
        print(f"（改写模型未配置：{type(exc).__name__}，不改稿）", file=sys.stderr)

    qual = getattr(config, "quality", None)
    audit_dir = resolve_project_path(
        getattr(qual, "audit_dir", "data/review") if qual else "data/review")
    recorder = AuditRecorder(audit_dir, timezone=config.app.timezone)
    orch = ReviewOrchestrator(
        config=qual.to_review_config() if qual else None,
        recorder=recorder,
        timezone=config.app.timezone,
    )
    adapters = adapter_key_by_name(config)

    def review_fn(*, task_id, draft, topic, task, revision_round=0):
        content_type = resolve_content_type(task) or str(getattr(task, "content_type", "") or "article")
        assets = []
        ref_problems: list = []
        try:
            key = media_key_of(task)
            if key:
                assets = list(registry.list_by_trend(key))
            assets, ref_problems = _cq_select_assets(assets, task, draft)
        except Exception:
            assets = []
        ctx = ReviewContext(
            content_id=task_id,
            content_type=content_type,
            version=1 + int(revision_round or 0),
            draft=draft,
            topic=topic,
            generation=(getattr(task, "payload", None) or {}).get("generation") or {"is_ai": True},
            assets=assets,
            media_required=content_type in ("article", "video"),
            media_ready=bool(assets),
            mode=str(config.app.mode),
            timezone=config.app.timezone,
            requires_image=content_type == "article",
            requires_video=content_type == "video",
            extra=_cq_extra_with_refs(_cq_review_extra(draft), ref_problems),
            vision=_build_vision_backend(),
        )
        # 现有 revision_round 机制：改写后为第 1 轮，且不再触发编排器内自动修改（最多 1 轮）
        return orch.review(ctx, revision_round=int(revision_round or 0), allow_revision=False)

    ids = [str(x) for x in (getattr(args, "task_ids", None) or []) if str(x).strip()]
    if not ids:
        print("请给出至少一个 task_id。", file=sys.stderr)
        return EXIT_ERROR

    reports = []
    rc = EXIT_OK
    try:
        for tid in ids:
            task = queue.get_task(tid)
            if task is None:
                task = _find_task(queue, tid)
            if task is None:
                reports.append({"task_id": tid, "ok": False, "reason": "找不到任务", "status": ""})
                rc = EXIT_ERROR
                continue
            item = revise_task(
                task=task, queue=queue, client=client, review_fn=review_fn,
                media_registry=registry, topic=_cq_review_topic(task, adapters),
                # D-065 第 2 项：删句后重新走 C3（与流水线同一调用与口径）
                c3_fn=lambda *, task, draft, topic: _c3_errors(config, queue, task, draft, topic),
                # D-066：无图时三码豁免的复判及格线，与审核同一口径（取不到则 None → 不豁免）
                no_image_pass_min=getattr(getattr(orch, "config", None), "score_pass_min", None),
            )
            reports.append(item)
            if not item.get("ok"):
                rc = EXIT_ERROR
            if not getattr(args, "json", False):
                mark = "已改稿晋级" if item.get("ok") else "未改稿"
                print(f"{item.get('task_id')} {mark} 状态={item.get('status')} {item.get('reason')}")
        if getattr(args, "json", False):
            print(_json.dumps({"results": reports}, ensure_ascii=False, indent=2))
    finally:
        queue.close()
        registry.close()
    return rc


def cmd_seal_init(args: argparse.Namespace) -> int:
    """显式初始化封签密钥：内部调用 seal_key.load()，只输出 kid 与路径，已存在则不覆盖。"""
    from content_quality.seal_key import (
        ENV_KEY_FILE, SealKeyError, key_file, load,
    )

    import os
    explicit = str(getattr(args, "key_file", "") or "").strip()
    old = os.environ.get(ENV_KEY_FILE)
    if explicit:
        os.environ[ENV_KEY_FILE] = explicit
    try:
        path = key_file()
        existed = path.is_file()
        try:
            ring = load()
        except SealKeyError as exc:
            print(f"封签密钥初始化失败：{exc}", file=sys.stderr)
            return EXIT_ERROR

        kid = getattr(getattr(ring, "active", None), "kid", "") or ""
        out_path = str(getattr(ring, "path", "") or path)
        print(f"kid={kid}")
        print(f"path={out_path}")
        print("already_exists=true" if existed else "created=true")
        if existed:
            print("未覆盖已有密钥文件")
        return EXIT_OK
    finally:
        # 不得把 --key-file 泄漏到进程环境，否则后续测试/命令会改读临时路径。
        if explicit:
            if old is None:
                os.environ.pop(ENV_KEY_FILE, None)
            else:
                os.environ[ENV_KEY_FILE] = old



def _positive_count(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("数量必须为正整数")
    return number


def build_parser() -> argparse.ArgumentParser:
    # --config 同时支持写在子命令前或后（argparse 的 parents 机制）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=None, help="配置文件路径（默认 config.yaml）")
    # V4.1.4 / P0-5：显式覆盖数据库路径。测试/审计必须用它，禁止靠正则改 YAML。
    common.add_argument(
        "--db", default=None,
        help="覆盖数据库路径（测试/审计专用；优先级高于 config 的 database.path）")

    parser = argparse.ArgumentParser(
        prog="ttauto",
        description=f"抖音热点采集 + 今日头条自动更新系统 v{__version__}",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", parents=[common], help="环境与依赖自检")
    p.add_argument("--network", action="store_true", help="额外探测各数据源连通性")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("init", parents=[common], help="初始化目录与数据库（幂等）")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("test", parents=[common], help="运行自动化测试")
    p.add_argument("--live", action="store_true", help="只跑需要真实网络的测试")
    p.add_argument("--all", action="store_true", help="跑全部测试（含 live）")
    p.add_argument("-k", default=None, help="pytest -k 过滤表达式")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("run", parents=[common], help="执行一次热点采集（只读，不发布）")
    p.add_argument("--source", action="append", default=None, help="只跑指定数据源（可重复）")
    p.add_argument("--no-enqueue", action="store_true", help="只采集不入队")
    p.add_argument("--allow-publish", action="store_true",
                   help="允许在 publish 模式下运行（阶段 2 默认拒绝）")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("generate", parents=[common],
                       help="用真实模型生成文案并推进队列（dry_run，不发布）")
    p.add_argument("--type", action="append", default=None,
                   help="只生成指定体裁（article/micro_post/video，可重复）")
    p.add_argument("--eligible-only", action="store_true", help="写作前按采集原文跳过资质不符或未知的选题")
    p.add_argument("--per-type", type=_positive_count, default=1, help="每种体裁处理多少条（默认 1）")
    p.add_argument("--allow-publish", action="store_true",
                   help="允许在 publish 模式下运行（阶段 3 默认拒绝）")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("assets", parents=[common], help="查看素材登记状态")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--limit", type=int, default=20, help="列出条数")
    p.set_defaults(func=cmd_assets)

    p = sub.add_parser("asset-import", parents=[common],
                       help="登记一份素材（本地文件或仅链接）")
    p.add_argument("--source-url", required=True, help="素材来源链接")
    p.add_argument("--media-type", required=True, choices=["image", "video", "audio"])
    p.add_argument("--trend-id", default=None, help="关联的热点 ID")
    p.add_argument("--file", default=None, help="本地文件路径（可选）")
    p.add_argument("--rights", default="unknown",
                   choices=["unknown", "owned", "licensed", "public_domain", "cc0"])
    p.add_argument("--evidence", default="", help="授权依据说明")
    p.add_argument("--restrictions", default="", help="使用限制")
    p.add_argument("--platform", default="", help="来源平台")
    p.add_argument("--reason", default="", help="失败/仅登记原因")
    p.set_defaults(func=cmd_asset_import)

    p = sub.add_parser(
        "illustrate-promote", parents=[common],
        help="为 QUALITY_PASSED 稿补 AI 自有图并重审，全部通过后晋级 READY")
    p.add_argument("task_ids", nargs="+", help="任务 ID（bind_id=task_id；只处理 QUALITY_PASSED）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.add_argument("--reuse-current", action="store_true",
                   help="不出图：稿件当前引用的素材全部已通过、C3 与复审 PASS 等全部通过才晋级 READY")
    p.set_defaults(func=cmd_illustrate_promote)

    p = sub.add_parser(
        "media-supersede", parents=[common],
        help="把稿件已换掉的旧 AI 图标为 superseded（默认只报告；--apply 才写库，生产库拒绝）")
    p.add_argument("task_ids", nargs="+", help="任务 ID（素材键 = trend_id，空则 task_id）")
    p.add_argument("--apply", action="store_true", help="写库（须过 db_guard；生产角色拒绝）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.set_defaults(func=cmd_media_supersede)

    p = sub.add_parser(
        "revise", parents=[common],
        help="自动改稿：只改写被标记为推测当事实的句子，重审 1 轮，全部通过才 QUALITY_PASSED→READY")
    p.add_argument("task_ids", nargs="+", help="任务 ID（只处理 QUALITY_PASSED）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.set_defaults(func=cmd_revise)

    p = sub.add_parser(
        "requeue-failed", parents=[common],
        help="D-063 受控重排：仅模型/网络类失败的 FAILED→SELECTED，重过新鲜度门，每任务默认至多 1 次，写审计")
    p.add_argument("--task", required=True, help="任务 ID（只处理 FAILED）")
    p.add_argument("--reason", required=True, help="重排理由（写入审计）")
    p.add_argument("--operator", default="", help="操作者（缺省取当前系统用户名）")
    p.add_argument("--now", default="",
                   help="仅 TTAUTO_DB_ROLE=test 可用：额外判定时钟（ISO，必须带时区）；新鲜度另按真实时钟判，审计时间恒为真实时钟")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.set_defaults(func=cmd_requeue_failed)

    p = sub.add_parser("seal-init", parents=[common],
                       help="初始化封签密钥（只输出 kid 与路径，已存在不覆盖）")
    p.add_argument("--key-file", default=None, help="密钥文件路径（推荐；也可用环境变量 TTAUTO_SEAL_KEY_FILE）")
    p.set_defaults(func=cmd_seal_init)

    # ---- scheduler 子命令组（阶段 3.5）----
    p = sub.add_parser("scheduler", parents=[common], help="定时调度控制（阶段 3.5）")
    ssub = p.add_subparsers(dest="scheduler_command", required=True)

    sp = ssub.add_parser("status", parents=[common], help="查看调度状态与当日配额完成情况")
    sp.add_argument("--json", action="store_true", help="输出 JSON")
    sp.set_defaults(func=cmd_scheduler_status)

    sp = ssub.add_parser("run-once", parents=[common], help="手动执行一次受控 dry_run（不发布）")
    sp.add_argument("--mode", default="dry_run", choices=["dry_run", "publish"],
                    help="运行模式（阶段 3.5 只允许 dry_run）")
    sp.add_argument("--type", action="append", default=None,
                    help="只处理指定体裁（article/micro_post/video，可重复）")
    sp.add_argument("--eligible-only", action="store_true", help="写作前按采集原文跳过资质不符或未知的选题")
    sp.add_argument("--max-calls", type=int, default=None, help="覆盖单次模型调用上限")
    sp.add_argument("--max-tasks", type=int, default=None, help="覆盖单次任务处理上限")
    sp.add_argument("--collect", action="store_true", default=False,
                    help="运行前先做一次热点与新闻正文采集（默认复用数据库已有任务；不启动调度器）")
    sp.add_argument("--allow-publish", action="store_true",
                    help="允许 publish 模式（默认拒绝；本阶段仍不会真实发布）")
    sp.add_argument("--json", action="store_true", help="输出 JSON 报告")
    sp.set_defaults(func=cmd_scheduler_run_once)

    sp = ssub.add_parser("start", parents=[common], help="启动定时调度（默认后台运行）")
    sp.add_argument("--foreground", action="store_true", help="在前台运行（Ctrl+C 退出）")
    sp.add_argument("--force", action="store_true", help="强制接管已有实例的锁")
    sp.set_defaults(func=cmd_scheduler_start)

    sp = ssub.add_parser("stop", parents=[common], help="停止调度进程")
    sp.add_argument("--timeout", type=int, default=20, help="优雅退出等待秒数")
    sp.add_argument("--force", action="store_true", help="兼容参数；超时未核实身份时拒绝自动强杀")
    sp.set_defaults(func=cmd_scheduler_stop)

    sp = ssub.add_parser("serve", parents=[common],
                         help="内部命令：前台运行 APScheduler 循环")
    sp.add_argument("--force", action="store_true", help="强制接管已有实例的锁")
    sp.set_defaults(func=cmd_scheduler_serve)

    p = sub.add_parser("status", parents=[common], help="查看任务队列状态")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("select", parents=[common],
                       help="V4.0：从 COLLECTED 候选打分挑 Top N（默认只读）")
    p.add_argument("--top-n", type=int, default=15,
                   help="返回前 N 条（默认 15）")
    p.add_argument("--limit", type=int, default=500,
                   help="扫描的候选上限（默认 500）")
    p.add_argument("--commit", action="store_true",
                   help="把选中任务流转 COLLECTED → SELECTED（默认只读不写）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_select)

    p = sub.add_parser("report", parents=[common], help="查看/生成报告")
    p.add_argument("--latest", action="store_true", help="打印最近一次采集报告")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("export", parents=[common],
                       help="复核 READY 任务并导出本地草稿（不发布、不改任务状态）")
    p.add_argument("--out", default="reports/drafts", help="输出目录（默认 reports/drafts）")
    p.add_argument("--type", action="append", default=None, choices=config_types(),
                   help="只导出指定体裁（可重复）")
    p.add_argument("--limit", type=_positive_count, default=50, help="最多导出条数")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("channels", parents=[common],
                       help="逐体裁核验发布通道（纯本地静态核验，不联网）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--write-report", action="store_true",
                   help="把核验结果写入 reports/PUBLISH_CHANNELS.md")
    p.set_defaults(func=cmd_channels)

    p = sub.add_parser("digest", parents=[common],
                       help="一屏运营摘要（只读；--push 才推送，默认不联网）")
    p.add_argument("--out", default="DIGEST.md",
                   help="Markdown 版输出文件名（写到 reports/）")
    p.add_argument("--markdown", action="store_true", help="输出 Markdown 而不是纯文本")
    p.add_argument("--push", action="store_true",
                   help="按 notify 配置向 webhook 推送（默认关闭时自动跳过）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_digest)

    # ---- V3.2 审核中心 ----
    p = sub.add_parser("cq", parents=[common],
                       help="V3.2 内容审核：review / gate / audit / rules（默认只读）")
    cs = p.add_subparsers(dest="cq_action", required=True)

    c1 = cs.add_parser("review", parents=[common],
                       help="对一条已有内容跑完整审核（9 检查 + 评分 + 审计）")
    c1.add_argument("task_id", help="任务 ID 或前 8 位前缀")
    c1.add_argument("--json", action="store_true", help="输出 JSON")
    c1.set_defaults(func=cmd_cq, cq_action="review")
    c1.add_argument(
        "--now", default="",
        help="审核参照时钟（ISO 时间串）；空则用系统时间。测试/审计注入用，"
             "不得让无法解析的值静默退回系统时间")

    c2 = cs.add_parser("gate", parents=[common],
                       help="重新执行放行闸门（发布前必跑；不采信旧 READY）")
    c2.add_argument("task_id", help="任务 ID 或前 8 位前缀")
    c2.add_argument("--json", action="store_true", help="输出 JSON")
    c2.set_defaults(func=cmd_cq, cq_action="gate")

    c3 = cs.add_parser("audit", parents=[common], help="查看审核审计统计")
    c3.add_argument("--json", action="store_true", help="输出 JSON")
    c3.set_defaults(func=cmd_cq, cq_action="audit")

    c4 = cs.add_parser("rules", parents=[common], help="列出合规规则库（含版本与生效日期）")
    c4.add_argument("--json", action="store_true", help="输出 JSON")
    c4.set_defaults(func=cmd_cq, cq_action="rules")

    c5 = cs.add_parser("daily", parents=[common],
                       help="§16 每日质量日报（15 项指标，只读）")
    c5.add_argument("--day", default="", help="日期 YYYY-MM-DD，默认今天")
    c5.add_argument("--write", action="store_true",
                    help="同时写入 reports/quality-<day>.md|.json")
    c5.add_argument("--json", action="store_true", help="输出 JSON")
    c5.set_defaults(func=cmd_cq, cq_action="daily")

    # ---- V4.1.3 官方通报证据链 ----
    p = sub.add_parser(
        "official", parents=[common],
        help="官方通报来源（V4.1.3）：采集证据、查看证据库与证据关联")
    osub = p.add_subparsers(dest="official_action", required=True)

    o1 = osub.add_parser("collect", parents=[common],
                         help="采集官方通报并写入证据库（只写入 official_notices）")
    o1.add_argument("--limit", type=int, default=0,
                    help="单源最多取几条，0 表示用配置值")
    o1.add_argument("--no-detail", action="store_true",
                    help="不抓详情页（只留标题/链接/日期，不产生原文摘要）")
    o1.set_defaults(func=cmd_official, official_action="collect")

    o2 = osub.add_parser("list", parents=[common],
                         help="查看证据库中的官方通报")
    o2.add_argument("--entity", default="", help="按涉案人员姓名过滤")
    o2.add_argument("--limit", type=int, default=30)
    o2.set_defaults(func=cmd_official, official_action="list")

    o3 = osub.add_parser("evidence", parents=[common],
                         help="查看「官方证据 ↔ 内容」关联记录")
    o3.add_argument("--task-id", default="", help="按任务过滤")
    o3.add_argument("--result", default="", help="按核实结论过滤（VERIFIED 等）")
    o3.add_argument("--limit", type=int, default=30)
    o3.set_defaults(func=cmd_official, official_action="evidence")

    # ---- V4.2-B1：公开新闻正文采集 ----
    p = sub.add_parser(
        "news", parents=[common],
        help="公开新闻正文来源（V4.2-B1）：采集正文、查看已入库新闻")
    nsub = p.add_subparsers(dest="news_action", required=True)

    n1 = nsub.add_parser("collect", parents=[common],
                         help="采集公开新闻（RSS + 详情页正文），写入任务队列")
    n1.add_argument("--limit", type=int, default=0,
                    help="单源最多抓几条文章，0 表示用配置值")
    n1.add_argument("--source", default="",
                    help="只采某个来源（配置里的 name），默认全部启用来源")
    n1.add_argument("--dry", action="store_true",
                    help="只抓取并打印结果，不写入任务队列")
    n1.set_defaults(func=cmd_news, news_action="collect")

    n2 = nsub.add_parser("list", parents=[common],
                         help="查看已入库的新闻任务（含正文状态与发布时间）")
    n2.add_argument("--limit", type=int, default=20)
    n2.add_argument("--source", default="", help="按来源过滤")
    n2.set_defaults(func=cmd_news, news_action="list")

    return parser


def cmd_news(args: argparse.Namespace) -> int:
    """V4.2-B1 公开新闻正文：采集 / 查看。

    **唯一受控入口**：业务模块不得自行写库，正文只能经这里进队列，
    且入库状态恒为 COLLECTED（正文不可用时 BLOCKED），
    要进 READY 仍须走既有 topic_review + 审核 + 素材闸门。
    """
    config = load_config(args.config)
    action = str(getattr(args, "news_action", "list") or "list")
    if action == "collect":
        if not config.news.enabled:
            print("news.enabled=false，拒绝联网采集新闻正文。", file=sys.stderr)
            return EXIT_ERROR
        _assert_queue_write_allowed(config)
    setup_logging(config.app.log_level, to_file=False, force=True)

    queue = _build_queue(config)
    queue.init_db()

    try:
        if action == "collect":
            return _news_collect(args, config, queue)
        return _news_list(args, queue)
    finally:
        queue.close()


def _news_collect(args: argparse.Namespace, config, queue: TaskQueue) -> int:
    from .collector.http import HttpClient
    from .collector.news import NewsCollectorService, enqueue_news_result

    if not config.news.enabled:
        print("news.enabled=false，拒绝联网采集新闻正文。")
        return EXIT_ERROR

    sources = list(config.enabled_news_sources)
    only = str(getattr(args, "source", "") or "").strip()
    if only:
        sources = [s for s in sources if s.name == only]
    if not sources:
        print("没有启用的新闻来源（news.sources）。")
        return EXIT_ERROR

    limit = int(getattr(args, "limit", 0) or 0) or config.news.max_items_per_source
    http = HttpClient(
        timeout_seconds=config.collector.timeout_seconds,
        max_retries=config.collector.max_retries,
        backoff_base_seconds=config.collector.backoff_base_seconds,
    )
    service = NewsCollectorService(
        http=http, timezone=config.app.timezone,
        min_content_length=config.news.min_content_length,
        min_interval_seconds=config.news.min_interval_seconds,
    )
    result = service.collect(sources, limit=limit)

    rows = [[o.name, str(o.http_status), "OK" if o.ok else "FAILED",
             str(o.entry_count), str(o.article_ok), str(o.article_failed),
             (o.error_type + " " + o.error)[:60]] for o in result.outcomes]
    _print("公开新闻采集", rows,
           ["来源", "HTTP", "状态", "条目数", "正文成功", "正文失败", "错误"])

    stats = result.stats()
    print(f"\n正文可用 {stats['content_ok']}/{stats['articles']} 条，"
          f"有发布时间 {stats['published_at_ok']} 条，"
          f"转载标记 {stats['reprints']} 条，独立来源 {stats['independent']} 条")

    if getattr(args, "dry", False):
        print("\n--dry：只抓取不写库。")
        for it in result.items:
            b = it.news_block()
            print(f"  [{b['content_status']:11s}] {b['content_length']:5d} 字 "
                  f"pub={b['published_at'] or 'MISSING'} "
                  f"{b['title'][:38]}")
        return EXIT_OK if result.any_success else EXIT_ALL_SOURCES_FAILED

    enq = enqueue_news_result(queue, result)
    created = enq["created"]
    blocked = enq["blocked"]
    skipped = enq["skipped_existing"]

    print(f"\n入库：新增 {created} 条（其中正文不可用 {blocked} 条已标记 BLOCKED），"
          f"已存在跳过 {skipped} 条")
    print("说明：新闻只进任务队列，不进 official_notices 证据库；"
          "入库状态为 COLLECTED，进入 SELECTED 仍须通过选题审核。")
    return EXIT_OK if result.any_success else EXIT_ALL_SOURCES_FAILED


def _news_list(args: argparse.Namespace, queue: TaskQueue) -> int:
    limit = max(1, int(getattr(args, "limit", 20) or 20))
    only = str(getattr(args, "source", "") or "").strip()
    tasks = queue.list_tasks(task_type="news", limit=max(limit * 5, 200),
                             order="created_at DESC, rowid DESC")
    rows = []
    for t in tasks:
        if only and getattr(t, "source", "") != only:
            continue
        news = (getattr(t, "payload", None) or {}).get("news") or {}
        rows.append([
            t.task_id[:8], t.status, (t.source or "")[:18],
            str(news.get("content_status") or "-"),
            str(news.get("content_length") or 0),
            (news.get("published_at") or "MISSING")[:19],
            str(news.get("published_at_status") or "-"),
            (news.get("content_sha256") or "")[:12],
            (t.title or "")[:34],
        ])
        if len(rows) >= limit:
            break
    _print("新闻任务", rows,
           ["任务", "状态", "来源", "正文", "字数", "发布时间", "时间状态",
            "正文SHA256", "标题"])
    if not rows:
        print("（暂无新闻任务；先执行 python main.py news collect）")
    return EXIT_OK


def cmd_official(args: argparse.Namespace) -> int:
    """V4.1.3 官方通报证据链：采集 / 查看通报 / 查看证据关联。"""
    config = load_config(args.config)
    action = str(getattr(args, "official_action", "list") or "list")
    if action == "collect":
        if not config.official.enabled:
            print("official.enabled=false，拒绝联网采集官方通报。", file=sys.stderr)
            return EXIT_ERROR
        _assert_queue_write_allowed(config)
    setup_logging(config.app.log_level, to_file=False, force=True)

    queue = _build_queue(config)
    queue.init_db()

    try:
        if action == "collect":
            return _official_collect(args, config, queue)
        if action == "list":
            return _official_list(args, queue)
        return _official_evidence(args, queue)
    finally:
        queue.close()


def _official_collect(args: argparse.Namespace, config, queue: TaskQueue) -> int:
    from .collector.http import HttpClient
    from .collector.official import collect_official
    from .queue import evidence as evidence_store

    if not config.official.enabled:
        print("official.enabled=false，拒绝联网采集官方通报。")
        return EXIT_ERROR

    sources = config.enabled_official_sources
    if not sources:
        print("没有启用的官方来源（official.sources）。")
        return EXIT_ERROR

    limit = int(getattr(args, "limit", 0) or 0) or config.official.max_items_per_source
    detail = 0 if getattr(args, "no_detail", False) else config.official.max_detail_fetch

    http = HttpClient(
        timeout_seconds=config.collector.timeout_seconds,
        max_retries=config.collector.max_retries,
        backoff_base_seconds=config.collector.backoff_base_seconds,
    )
    result = collect_official(
        sources, http=http, max_items=limit, max_detail_fetch=detail,
        timezone=config.app.timezone)

    rows = [[o.name, o.adapter, "OK" if o.ok else "FAILED",
             str(o.notice_count), str(o.detail_ok), str(o.detail_failed),
             (o.error_type + " " + o.error)[:70]] for o in result.outcomes]
    _print("官方通报采集", rows,
           ["来源", "适配器", "状态", "通报数", "详情成功", "详情失败", "错误"])

    stats = evidence_store.ingest(queue, result.items)
    print(f"\n写入证据库：新增/覆盖 {stats['ingested']} 条，"
          f"跳过 {stats['skipped']} 条，其中 {stats['without_entity']} 条没有具体人员"
          f"（无法用于核实人员指控）")
    print("说明：官方通报只进 official_notices 证据库，不进入任务队列、不参与选题排序。")
    return EXIT_OK if result.any_success else EXIT_ALL_SOURCES_FAILED


def _official_list(args: argparse.Namespace, queue: TaskQueue) -> int:
    entity = str(getattr(args, "entity", "") or "").strip()
    notices = queue.list_official_notices(entity=entity or None,
                                          limit=int(getattr(args, "limit", 30) or 30))
    rows = [[n["event_id"][:14], n["title"][:38], n["involved_entity"] or "-",
             n["claim_code"] or "-", (n["published_at"] or "-")[:10],
             "有摘要" if n["excerpt"] else "无摘要"] for n in notices]
    _print(f"官方通报（{len(notices)} 条{('，实体=' + entity) if entity else ''}）", rows,
           ["event_id", "标题", "涉案人员", "指控类型", "发布日期", "原文摘要"])
    return EXIT_OK


def _official_evidence(args: argparse.Namespace, queue: TaskQueue) -> int:
    task_id = str(getattr(args, "task_id", "") or "").strip()
    result_filter = str(getattr(args, "result", "") or "").strip().upper()
    rows_raw = queue.list_official_evidence(
        task_id=task_id or None, result=result_filter or None,
        limit=int(getattr(args, "limit", 30) or 30))
    rows = [[r["content_fingerprint"][:12], r["task_id"] or "-",
             r["content_type"] or "-", r["involved_entity"] or "-",
             r["verification_result"], (r["official_source_url"] or "-")[:40]]
            for r in rows_raw]
    _print(f"官方证据关联记录（{len(rows_raw)} 条）", rows,
           ["内容指纹", "任务", "体裁", "涉案人员", "核实结论", "官方链接"])

    summary = {"VERIFIED": 0, "NOT_SELECTED": 0}
    for r in rows_raw:
        summary[r["verification_result"]] = summary.get(r["verification_result"], 0) + 1
    print("\n结论分布：" + "，".join(f"{k}={v}" for k, v in sorted(summary.items())))
    if not task_id and not result_filter:
        print("提示：只有 VERIFIED 且内容指纹与当前内容一致的记录，才允许内容通过公共事件核实关卡。")
    return EXIT_OK


def _extract_config_arg(argv: List[str]) -> Optional[str]:
    """提取 --config 的值，兼容前置写法（--config x.yaml cmd）与等号写法。

    背景：argparse 的子解析器（含 scheduler 的二级子解析器）会用自身
    ``--config`` 的默认值 None 覆盖父级已解析的值，导致 ``--config`` 写在
    子命令之前时被清空。这里在解析前独立扫描一次 argv 作为兜底。
    """
    for i, a in enumerate(argv):
        if a == "--config":
            if i + 1 < len(argv):
                return argv[i + 1]
            return None
        if a.startswith("--config="):
            return a.split("=", 1)[1]
    return None


def _extract_db_arg(argv: List[str]) -> Optional[str]:
    """提取 ``--db`` 的值（理由与 :func:`_extract_config_arg` 相同）。"""
    for i, a in enumerate(argv):
        if a == "--db":
            if i + 1 < len(argv):
                return argv[i + 1]
            return None
        if a.startswith("--db="):
            return a.split("=", 1)[1]
    return None


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    preset_config = _extract_config_arg(argv)
    preset_db = _extract_db_arg(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    # 前置 --config 会被子解析器默认值清空，这里用预扫描值兜底
    if preset_config is not None and getattr(args, "config", None) is None:
        args.config = preset_config
    if preset_db is not None and getattr(args, "db", None) is None:
        args.db = preset_db
    # V4.1.4 / P0-5：数据库路径覆盖走显式 CLI 参数 → 环境变量 → config.db_path。
    # 这条链路上每一步都是"明确给出的值"；任何一步读不到都直接报错，
    # **不会**像历史上那样靠正则改 YAML 静默回退到真实库。
    previous_db = os.environ.get("TTAUTO_DB_PATH")
    if getattr(args, "db", None):
        os.environ["TTAUTO_DB_PATH"] = str(args.db)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return EXIT_ERROR
    except (DatabasePathError, DatabaseWriteRefused) as exc:
        # 隔离守卫的拒绝信息要原样打出来：它是"为什么没写成"的唯一线索。
        print(f"数据库安全守卫拒绝执行：{exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:  # pragma: no cover
        print("已中断", file=sys.stderr)
        return EXIT_ERROR
    finally:
        # A caller can run several CLI commands in one interpreter.
        if getattr(args, "db", None):
            if previous_db is None:
                os.environ.pop("TTAUTO_DB_PATH", None)
            else:
                os.environ["TTAUTO_DB_PATH"] = previous_db


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
