"""锁死授权判定与配额计数跟注入的上海时钟走，而不是 date.today() 或 import 日。

不放宽既有权益、配额、时钟断言；不把 unknown 做成已授权。
"""
from __future__ import annotations

import hashlib
import io
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from content_quality import license_checker as license_checker_mod
from content_quality import license_policy as license_policy_mod
from content_quality.config import ReviewConfig
from content_quality.license_policy import structured_publish_candidate
from ttauto.media.ai_illustration import (
    AI_ILLUST_LICENSE_REJECTED,
    GenerationRaw,
    IllustrationService,
)
from ttauto.media.registry import DOWNLOADED, LICENSE_COLUMNS, RIGHTS_LICENSED, RIGHTS_OWNED, RIGHTS_UNKNOWN
from ttauto.scheduler import DailyQuota, compute_daily_counters
from ttauto.timeutil import get_tz, now_iso, today as shanghai_today

TZ = "Asia/Shanghai"
# 固定的「两套日期不一致」场景：上海已是 11-14，date.today() 仍落在 11-13
SH_NOW = datetime(2026, 11, 14, 0, 30, 0, tzinfo=get_tz(TZ))
SH_DAY = date(2026, 11, 14)
LAG_DAY = date(2026, 11, 13)
# 配额跨午夜：import 时 11-13 23:50，调用时 11-14 00:10
IMPORT_NOW = datetime(2026, 11, 13, 23, 50, 0, tzinfo=get_tz(TZ))
CALL_NOW = datetime(2026, 11, 14, 0, 10, 0, tzinfo=get_tz(TZ))


def _inject_shanghai(monkeypatch, when: datetime) -> None:
    """只注入 timeutil.now；now_iso / today 都经 now 派生，不另起一套时钟。"""
    import ttauto.timeutil as tu

    if when.tzinfo is None:
        when = when.replace(tzinfo=tu.get_tz(TZ))
    monkeypatch.setattr(tu, "now", lambda tz_name=None: when)


def _lag_module_date_today(monkeypatch, module, lagged: date) -> None:
    """只改该模块里的 date.today()，保留 date(...) / date.fromisoformat。"""
    real = module.date

    class DateShim:
        def __new__(cls, *args, **kwargs):
            return real(*args, **kwargs)

        @staticmethod
        def today():
            return lagged

        fromisoformat = staticmethod(real.fromisoformat)
        fromordinal = staticmethod(real.fromordinal)
        fromtimestamp = staticmethod(real.fromtimestamp)

    monkeypatch.setattr(module, "date", DateShim)


def _lag_date_today(monkeypatch, lagged: date) -> None:
    _lag_module_date_today(monkeypatch, license_policy_mod, lagged)
    _lag_module_date_today(monkeypatch, license_checker_mod, lagged)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Media:
    def __init__(self, tmp_path: Path, tag: str = "clk") -> None:
        self.image = tmp_path / f"{tag}.jpg"
        self.image.write_bytes(b"\xff\xd8\xff\xe0" + f"IMAGE-{tag}".encode())
        self.doc = tmp_path / f"{tag}-license.txt"
        self.doc.write_bytes(f"CONTRACT-{tag}".encode())
        self.image_sha = _sha(self.image.read_bytes())
        self.doc_sha = _sha(self.doc.read_bytes())


def _ledger(**over):
    base = dict(
        rights_holder="某某图片社",
        license_type="non_exclusive",
        license_source="written_contract",
        license_valid_from="2025-01-01",
        license_valid_until="2030-01-01",
        license_territory="worldwide",
        allowed_uses=json.dumps(["editorial", "commercial", "adapt"]),
        attribution_required=1,
        attribution_text="图：某某图片社",
        portrait_rights_status="cleared",
    )
    base.update(over)
    return base


def _asset(media: _Media, **over) -> SimpleNamespace:
    base = dict(
        asset_id="asset-clock-1",
        media_type="image",
        rights_status=RIGHTS_LICENSED,
        verification_status="VERIFIED",
        download_status=DOWNLOADED,
        local_path=str(media.image),
        sha256=media.image_sha,
        license_evidence="合同 A-1",
        usage_restrictions="",
        source_url="https://example.org/a.jpg",
        payload={},
        file_present=True,
        publish_candidate=True,
        license_document_path=str(media.doc),
        license_document_sha256=media.doc_sha,
        **_ledger(),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _png(w=640, h=400, color=(80, 140, 200)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeGen:
    def __init__(self, data=None, ok=True, model="test-fake-v1"):
        self.calls = 0
        self._data = data if data is not None else _png()
        self._ok = ok
        self._model = model

    def generate(self, prompt, *, context):
        self.calls += 1
        if not self._ok:
            return GenerationRaw(
                ok=False, code="AI_ILLUST_GENERATE_FAILED",
                reason="fake generate fail", prompt_used=prompt,
            )
        return GenerationRaw(ok=True, data=self._data, model=self._model, prompt_used=prompt)


def test_license_judgment_follows_injected_shanghai_date_when_date_today_disagrees(
        tmp_path, monkeypatch):
    """date.today() 落后一天时，授权判定仍按注入的上海日，不得误报尚未生效。"""
    _inject_shanghai(monkeypatch, SH_NOW)
    _lag_date_today(monkeypatch, LAG_DAY)
    assert license_policy_mod.date.today() == LAG_DAY
    assert shanghai_today(TZ) == SH_DAY
    assert now_iso(TZ)[:10] == "2026-11-14"

    media = _Media(tmp_path)
    # 生成路径会把 license_valid_from 写成上海当日
    asset = _asset(media, license_valid_from="2026-11-14", license_valid_until="perpetual")
    verdict = structured_publish_candidate(asset, columns=set(LICENSE_COLUMNS))
    assert "IMG_LICENSE_NOT_YET_VALID" not in verdict.codes, verdict.codes
    assert verdict.ok is True, verdict.reasons

    audited = license_checker_mod.audit_asset(asset, ReviewConfig())
    assert "IMG_LICENSE_NOT_YET_VALID" not in audited.structured_codes
    assert audited.expired is False
    assert audited.releases is True


def test_license_judgment_still_blocks_not_yet_valid_on_injected_shanghai_date(
        tmp_path, monkeypatch):
    """注入的上海日早于生效日时，即使 date.today() 已到生效日，仍必须判定尚未生效。"""
    early = datetime(2026, 11, 13, 16, 0, 0, tzinfo=get_tz(TZ))
    _inject_shanghai(monkeypatch, early)
    _lag_date_today(monkeypatch, date(2026, 11, 14))
    assert shanghai_today(TZ) == date(2026, 11, 13)
    assert license_policy_mod.date.today() == date(2026, 11, 14)

    media = _Media(tmp_path)
    asset = _asset(media, license_valid_from="2026-11-14", license_valid_until="perpetual")
    verdict = structured_publish_candidate(asset, columns=set(LICENSE_COLUMNS))
    assert verdict.ok is False, verdict.codes
    assert "IMG_LICENSE_NOT_YET_VALID" in verdict.codes

    audited = license_checker_mod.audit_asset(asset, ReviewConfig())
    assert audited.releases is False
    assert "IMG_LICENSE_NOT_YET_VALID" in audited.structured_codes


def test_license_expired_follows_injected_shanghai_date_not_date_today(
        tmp_path, monkeypatch):
    """到期日已过上海日时，即使 date.today() 仍在有效期内，也必须判过期。"""
    _inject_shanghai(monkeypatch, SH_NOW)
    _lag_date_today(monkeypatch, date(2026, 11, 12))
    assert shanghai_today(TZ) == SH_DAY
    assert license_policy_mod.date.today() == date(2026, 11, 12)

    media = _Media(tmp_path)
    asset = _asset(media, license_valid_from="2025-01-01", license_valid_until="2026-11-13")
    verdict = structured_publish_candidate(asset, columns=set(LICENSE_COLUMNS))
    assert verdict.ok is False, verdict.codes
    assert "IMG_LICENSE_EXPIRED" in verdict.codes

    audited = license_checker_mod.audit_asset(asset, ReviewConfig())
    assert audited.expired is True
    assert audited.releases is False
    assert "IMG_LICENSE_EXPIRED" in audited.structured_codes or audited.expired


def test_ai_illustration_license_follows_shanghai_clock_when_date_today_disagrees(
        media_service, monkeypatch):
    """AI 配图写入的生效日与判定必须跟上海时钟；date.today() 落后不得误拒。"""
    _inject_shanghai(monkeypatch, SH_NOW)
    _lag_date_today(monkeypatch, LAG_DAY)

    out = IllustrationService(FakeGen()).ensure_for_topic(
        media_service, {"title": "周末家常菜", "trend_id": "t-clock-lag"},
    )
    assert out.ok is True, (out.code, out.reason)
    assert out.code != AI_ILLUST_LICENSE_REJECTED
    rec = out.record
    assert rec is not None
    assert rec.license_valid_from == "2026-11-14"
    assert rec.rights_status == RIGHTS_OWNED
    verdict = structured_publish_candidate(rec)
    assert "IMG_LICENSE_NOT_YET_VALID" not in verdict.codes, verdict.codes
    assert verdict.ok is True, verdict.reasons


def test_quota_counters_follow_call_time_shanghai_date_across_midnight(
        queue, tmp_path, monkeypatch):
    """全量跨午夜时，计数必须跟调用时的上海日，不能使用 import 时冻结的日期。"""
    import ttauto.timeutil as tu
    from ttauto.media import MediaRegistry
    from ttauto.media.registry import DOWNLOADED as DL

    _inject_shanghai(monkeypatch, IMPORT_NOW)
    stale_today = tu.now_iso(TZ)[:10]
    assert stale_today == "2026-11-13"

    _inject_shanghai(monkeypatch, CALL_NOW)
    call_day = tu.now_iso(TZ)[:10]
    assert call_day == "2026-11-14"
    assert call_day != stale_today

    queue.create_task(task_type="hotspot", dedup_key="h1", title="热点1")
    queue.create_task(task_type="hotspot", dedup_key="h2", title="热点2")
    old, _ = queue.create_task(task_type="hotspot", dedup_key="h-old", title="旧热点")
    queue.conn.execute(
        "UPDATE tasks SET created_at = ? WHERE task_id = ?",
        ("2020-01-01T00:00:00+08:00", old.task_id),
    )

    c = compute_daily_counters(queue, DailyQuota(), day=call_day)
    assert c.collected_hotspots == 2
    stale = compute_daily_counters(queue, DailyQuota(), day=stale_today)
    assert stale.collected_hotspots == 0

    reg = MediaRegistry(tmp_path / "media.db", timezone=TZ)
    reg.init_db()
    f = tmp_path / "a.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    reg.register(
        source_url="https://x/owned.png", media_type="image",
        local_path=str(f), download_status=DL,
        rights_status="owned", verification_status="VERIFIED",
    )
    reg.register(source_url="https://x/unknown.png", media_type="image",
                 rights_status=RIGHTS_UNKNOWN)

    c_media = compute_daily_counters(
        queue, DailyQuota(), day=call_day, media_registry=reg,
    )
    assert c_media.collected_hotspots == 2
    assert c_media.media_checked_ok == 1
    assert c_media.media_blocked == 1
    stale_media = compute_daily_counters(
        queue, DailyQuota(), day=stale_today, media_registry=reg,
    )
    assert stale_media.media_checked_ok == 0
    assert stale_media.media_blocked == 0
    reg.close()
