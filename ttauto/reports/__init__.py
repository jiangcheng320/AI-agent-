"""运行报告与日报生成。"""
from .generator import (
    latest_report,
    render_collect_report,
    render_daily_report,
    render_pipeline_report,
    render_scheduler_report,
    render_status_report,
    save_collect_run,
    save_daily_report,
    save_pipeline_run,
    save_scheduler_run,
    write_json,
)

__all__ = [
    "render_collect_report",
    "render_status_report",
    "render_pipeline_report",
    "render_scheduler_report",
    "render_daily_report",
    "save_collect_run",
    "save_pipeline_run",
    "save_scheduler_run",
    "save_daily_report",
    "latest_report",
    "write_json",
]
