"""阶段 3.5：每日配额 / 持久化计数器 / 模型预算测试（离线）。

重点：计数器完全从持久化记录（SQLite / 素材库）推导，
因此「进程重启后」结果不变，也不会重复计数或重复生成。
"""
from __future__ import annotations

from ttauto.media import MediaRegistry
from ttauto.media.registry import DOWNLOADED, RIGHTS_UNKNOWN
from ttauto.queue import (
    CONTENT_GENERATED,
    QUALITY_PASSED,
    READY,
    RUNNING,
    TaskQueue,
)
from ttauto.scheduler import (
    DailyQuota,
    RunBudget,
    assign_content_types,
    compute_daily_counters,
    quota_from_config,
    quota_mismatch_warning,
)
from ttauto.timeutil import now_iso
from ttauto.writer import ARTICLE, MICRO_POST, VIDEO

TZ = "Asia/Shanghai"


def _today() -> str:
    """调用时的上海日期，不在 import 时冻结（全量可能跨午夜）。"""
    return now_iso(TZ)[:10]


# ------------------------------------------------------------------ 配额
def test_quota_defaults_and_totals():
    q = DailyQuota()
    assert (q.article, q.micro_post, q.video) == (2, 2, 1)
    assert q.total == 5
    assert q.for_type(ARTICLE) == 2
    assert q.for_type("nope") == 0
    assert q.as_dict()["total"] == 5


def test_quota_from_config(app_config):
    q = quota_from_config(app_config)
    assert q.total == app_config.limits.daily_target == 5


def test_assign_content_types_expands():
    types = assign_content_types(DailyQuota(article=1, micro_post=2, video=3))
    assert types.count(ARTICLE) == 1
    assert types.count(MICRO_POST) == 2
    assert types.count(VIDEO) == 3
    assert len(types) == 6


def test_quota_mismatch_warning(app_config):
    assert quota_mismatch_warning(app_config) is None   # daily_target == 2+2+1
    app_config.limits.daily_target = 9
    warn = quota_mismatch_warning(app_config)
    assert warn is not None and "不一致" in warn


# ------------------------------------------------------------------ 预算
def test_run_budget_flow():
    b = RunBudget(max_model_calls=2)
    assert b.remaining == 2 and not b.exhausted
    assert b.allow(2) is True
    assert b.consume() is True and b.used == 1
    assert b.consume() is True and b.used == 2
    assert b.exhausted is True
    assert b.consume() is False            # 超限不改变计数
    assert b.used == 2
    assert b.allow(1) is False


def test_run_budget_zero_disallows_calls():
    b = RunBudget(max_model_calls=0)
    assert b.exhausted is True
    assert b.consume() is False
    assert b.to_dict()["remaining"] == 0


# ------------------------------------------------------- 计数器（持久化）
def _make_gen_task(queue: TaskQueue, *, key: str, ctype: str, status: str,
                   ok: bool = True, day: str | None = None):
    if day is None:
        day = _today()
    payload = {
        "content": {"content_type": ctype, "title": f"{ctype}-标题", "body": "正文内容足够长以通过校验"},
        "generation": {"ok": ok, "generated_at": f"{day}T09:00:00+08:00",
                       "status": "OK" if ok else "FAILED"},
    }
    task, _ = queue.create_task(
        task_type="hotspot", dedup_key=key, title=f"{ctype} 热点", payload=payload,
        status=status,
    )
    return task


def test_counters_count_collected_hotspots_of_the_day(queue):
    queue.create_task(task_type="hotspot", dedup_key="h1", title="热点1")
    queue.create_task(task_type="hotspot", dedup_key="h2", title="热点2")
    # 一条不是当天的
    old, _ = queue.create_task(task_type="hotspot", dedup_key="h-old", title="旧热点")
    queue.conn.execute("UPDATE tasks SET created_at = ? WHERE task_id = ?",
                       ("2020-01-01T00:00:00+08:00", old.task_id))

    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.collected_hotspots == 2


def test_counters_count_generated_by_type_and_status(queue):
    _make_gen_task(queue, key="a1", ctype=ARTICLE, status=QUALITY_PASSED)
    _make_gen_task(queue, key="a2", ctype=ARTICLE, status=READY)
    _make_gen_task(queue, key="m1", ctype=MICRO_POST, status=READY)

    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.generated(ARTICLE) == 2
    assert c.generated(MICRO_POST) == 1
    assert c.generated(VIDEO) == 0
    assert c.generated_total == 3
    # QUALITY_PASSED / READY 都算质量通过
    assert c.quality_passed == 3
    # 只有 READY 算发布候选
    assert c.publish_candidates == 2
    assert c.published == 0


def test_counters_exclude_other_days(queue):
    _make_gen_task(queue, key="today", ctype=ARTICLE, status=READY)
    _make_gen_task(queue, key="yesterday", ctype=ARTICLE, status=READY, day="2020-01-01")

    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.generated(ARTICLE) == 1


def test_counters_count_generation_failures(queue):
    _make_gen_task(queue, key="f1", ctype=ARTICLE, status=CONTENT_GENERATED, ok=False)
    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.generation_failed == 1
    assert c.generated(ARTICLE) == 0


def test_counters_run_status_only_quality_ok(queue):
    _make_gen_task(queue, key="run1", ctype=VIDEO, status=RUNNING)
    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.generated(VIDEO) == 1
    assert c.quality_passed == 1
    assert c.publish_candidates == 0


def test_deficit_and_total(queue):
    _make_gen_task(queue, key="a1", ctype=ARTICLE, status=READY)
    _make_gen_task(queue, key="m1", ctype=MICRO_POST, status=READY)
    c = compute_daily_counters(queue, DailyQuota(article=2, micro_post=2, video=1), day=_today())
    assert c.deficit(ARTICLE) == 1
    assert c.deficit(MICRO_POST) == 1
    assert c.deficit(VIDEO) == 1
    assert c.total_deficit == 3
    assert c.quota_satisfied is False


def test_quota_satisfied_true(queue):
    for i in range(2):
        _make_gen_task(queue, key=f"a{i}", ctype=ARTICLE, status=READY)
    for i in range(2):
        _make_gen_task(queue, key=f"m{i}", ctype=MICRO_POST, status=READY)
    _make_gen_task(queue, key="v0", ctype=VIDEO, status=QUALITY_PASSED)
    c = compute_daily_counters(queue, DailyQuota(), day=_today())
    assert c.total_deficit == 0
    assert c.quota_satisfied is True


def test_counters_stable_across_reopen(fresh_queue):
    q1 = fresh_queue("c.db")
    _make_gen_task(q1, key="a1", ctype=ARTICLE, status=READY)
    c1 = compute_daily_counters(q1, DailyQuota(), day=_today())
    q1.close()

    q2 = fresh_queue("c.db")
    c2 = compute_daily_counters(q2, DailyQuota(), day=_today())
    assert c1.generated(ARTICLE) == c2.generated(ARTICLE) == 1
    assert c2.collected_hotspots == c1.collected_hotspots
    q2.close()


# ------------------------------------------------------- 素材计数器
def test_counters_media_from_registry(queue, tmp_path):
    reg = MediaRegistry(tmp_path / "media.db", timezone=TZ)
    reg.init_db()
    f = tmp_path / "a.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    reg.register(source_url="https://x/owned.png", media_type="image",
                 local_path=str(f), download_status=DOWNLOADED,
                 rights_status="owned", verification_status="VERIFIED")
    reg.register(source_url="https://x/unknown.png", media_type="image",
                 rights_status=RIGHTS_UNKNOWN)

    c = compute_daily_counters(queue, DailyQuota(), day=_today(), media_registry=reg)
    assert c.media_checked_ok == 1
    assert c.media_blocked == 1
    reg.close()


def test_counters_publish_channel_passthrough(queue):
    c = compute_daily_counters(queue, DailyQuota(), day=_today(), publish_channel="DRY_RUN")
    assert c.publish_channel == "DRY_RUN"
    assert c.to_dict()["quota"]["total"] == 5
    assert "deficit" in c.to_dict()
