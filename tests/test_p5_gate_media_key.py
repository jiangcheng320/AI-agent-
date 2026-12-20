"""端到端演练修复 B：放行闸门按 trend_id 或 task_id 查素材。

演练（6854d4c）中，新闻任务 trend_id 为空，素材按 task_id 登记，闸门却因
「没有 trend_id」直接跳过素材查询，报「一条都没登记」。本组锁死：
* trend_id 为空时以 task_id 查素材；有 trend_id 时仍按 trend_id 查；
* 查到 UNKNOWN 素材照样判 license_ok / media_ok 不通过（权益、素材判定不放宽）；
* 素材库读取异常仍失败关闭。
"""
from __future__ import annotations

from types import SimpleNamespace

from content_quality import AuditRecorder, ReleaseGate


class _Queue:
    def __init__(self, tasks):
        self._tasks = {t.task_id: t for t in tasks}

    def get_task(self, task_id):
        return self._tasks.get(str(task_id))


class _SpyRegistry:
    """只在查询键与登记键一致时返回素材，并记下每次查询的键。"""

    def __init__(self, key, assets):
        self.key = key
        self.assets = list(assets)
        self.queried = []

    def list_by_trend(self, trend_id):
        self.queried.append(trend_id)
        return list(self.assets) if trend_id == self.key else []


class _BrokenRegistry:
    def list_by_trend(self, trend_id):
        raise RuntimeError("db locked")


def _unknown_asset():
    return SimpleNamespace(asset_id="a-unknown-1", media_type="image",
                           rights_status="unknown", verification_status="UNVERIFIED",
                           file_present=False, publish_candidate=False, sha256="")


def _task(task_id, trend_id):
    return SimpleNamespace(
        task_id=task_id, status="READY", content_type="article", trend_id=trend_id,
        title="男篮世预赛中国队主场取胜",
        payload={"content": {"content_type": "article", "title": "中国男篮主场取胜",
                             "body": "比赛过程平稳。"}},
    )


def _gate(tmp_path, task, registry):
    rec = AuditRecorder(tmp_path / "review", timezone="Asia/Shanghai")
    return ReleaseGate(rec, timezone="Asia/Shanghai", task_queue=_Queue([task]),
                       media_registry=registry)


def _check(res, name):
    return [c for c in res.checks if c.name == name]


def test_news_task_without_trend_id_queries_assets_by_task_id(tmp_path):
    task = _task("t-p5-news-1", None)
    reg = _SpyRegistry("t-p5-news-1", [_unknown_asset()])
    res = _gate(tmp_path, task, reg).check_by_task_id("t-p5-news-1")
    assert reg.queried == ["t-p5-news-1"]
    assert [a["asset_id"] for a in res.assets] == ["a-unknown-1"]


def test_unknown_asset_found_by_task_id_still_fails_license(tmp_path):
    task = _task("t-p5-news-2", None)
    reg = _SpyRegistry("t-p5-news-2", [_unknown_asset()])
    res = _gate(tmp_path, task, reg).check_by_task_id("t-p5-news-2")
    assert res.ok is False
    # 无审核记录时 media_ok/license_ok 不单列；结构化授权逐条判定必须出现且不通过
    st = _check(res, "media_license_structured")
    assert st and st[0].ok is False
    assert res.assets[0]["license_ok"] is False
    assert res.assets[0]["license_codes"]


def test_trend_id_still_preferred_when_present(tmp_path):
    task = _task("t-p5-hot-1", "7695000467810746422")
    reg = _SpyRegistry("7695000467810746422", [_unknown_asset()])
    res = _gate(tmp_path, task, reg).check_by_task_id("t-p5-hot-1")
    assert reg.queried == ["7695000467810746422"]
    assert len(res.assets) == 1


def test_registry_error_with_task_id_key_fails_closed(tmp_path):
    task = _task("t-p5-news-3", None)
    res = _gate(tmp_path, task, _BrokenRegistry()).check_by_task_id("t-p5-news-3")
    assert res.ok is False
    assert any(c.name == "MEDIA_STORE_ERROR" for c in res.checks)
