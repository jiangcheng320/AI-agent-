# -*- coding: utf-8 -*-
"""S.5 解素材死锁：接线 archive_bytes + 打通 asset-import 落盘。

不放宽 require_media_for，不改 rights_status 默认值，不碰平台图，
不打开 media.download_enabled。验收：至少 1 条 article 走完素材闸门到 READY，
且 has_candidate=True。
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from ttauto.cli import EXIT_OK, main
from ttauto.media import DownloadDisabledError, MediaArchiver, MediaError, compute_sha256
from ttauto.queue import QUALITY_PASSED, READY
from ttauto.writer import ARTICLE


def test_archive_bytes_local_import_writes_when_download_disabled(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=False)
    data = b"owned-local-bytes"
    asset = archiver.archive_bytes(
        data,
        kind="image",
        source_url="local-import://mine.bin",
        filename="mine.bin",
        license_status="owned",
        origin="local_import",
    )
    assert Path(asset.path).is_file()
    assert Path(asset.path).read_bytes() == data
    assert asset.sha256 == compute_sha256(data)
    assert asset.license_status == "owned"


def test_archive_bytes_download_still_refused_when_disabled(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=False)
    with pytest.raises(DownloadDisabledError):
        archiver.archive_bytes(
            b"data", kind="image", source_url="https://cdn.example/a.jpg", filename="a.jpg"
        )
    with pytest.raises(DownloadDisabledError):
        archiver.archive_bytes(
            b"data", kind="image", source_url="https://cdn.example/a.jpg",
            filename="a.jpg", origin="download",
        )


def test_archive_bytes_rejects_unknown_origin(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", download_enabled=True)
    with pytest.raises(MediaError, match="未知归档来源"):
        archiver.archive_bytes(
            b"data", kind="image", source_url="u", filename="a.jpg", origin="network"
        )


def test_import_asset_owned_calls_archive_bytes(media_service, png_bytes):
    seen = {}

    real = MediaArchiver.archive_bytes

    def wrapped(self, data, *args, **kwargs):
        seen["origin"] = kwargs.get("origin")
        seen["called"] = True
        return real(self, data, *args, **kwargs)

    with patch.object(MediaArchiver, "archive_bytes", wrapped):
        result = media_service.import_asset(
            source_url="https://self.example.com/cover.png",
            media_type="image",
            trend_id="t-s5-archive",
            rights_status="owned",
            license_evidence="自有拍摄",
            data=png_bytes,
            filename="cover.png",
        )

    assert seen.get("called") is True
    assert seen.get("origin") == "local_import"
    assert result.saved_file is True
    assert result.record.publish_candidate is True
    assert result.record.local_path
    assert Path(result.record.local_path).is_file()
    assert Path(result.record.local_path).read_bytes() == png_bytes


def test_import_asset_unknown_still_skips_archive(media_service, png_bytes, tmp_path):
    called = {"n": 0}
    real = MediaArchiver.archive_bytes

    def wrapped(self, data, *args, **kwargs):
        called["n"] += 1
        return real(self, data, *args, **kwargs)

    with patch.object(MediaArchiver, "archive_bytes", wrapped):
        result = media_service.import_asset(
            source_url="https://cdn.example.com/hot.jpg",
            media_type="image",
            trend_id="t-s5-unknown",
            rights_status="unknown",
            data=png_bytes,
            filename="hot.jpg",
        )

    assert called["n"] == 0
    assert result.saved_file is False
    assert result.record.rights_status == "unknown"
    assert result.record.local_path is None
    assert result.record.publish_candidate is False
    media_dir = tmp_path / "media"
    assert not media_dir.exists() or not any(p.is_file() for p in media_dir.rglob("*"))


def _write_cli_config(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    db = (root / "tasks.db").as_posix()
    media_dir = (root / "media").as_posix()
    text = f"""
app:
  mode: dry_run
  timezone: Asia/Shanghai
  log_level: INFO
collector:
  timeout_seconds: 5
  max_retries: 1
  backoff_base_seconds: 0.0
  max_items_per_source: 100
database:
  path: "{db}"
  busy_timeout_ms: 3000
  journal_mode: WAL
queue:
  max_attempts: 3
limits:
  daily_target: 5
media:
  dir: "{media_dir}"
  download_enabled: false
  default_license: unknown
  require_media_for:
    - article
    - video
publisher:
  enabled: false
"""
    cfg = root / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    return str(cfg)


def test_cli_asset_import_owned_lands_and_article_reaches_ready(
    tmp_path, png_bytes, pipeline_env, seed, capsys, owned_image_ledger
):
    """验收：cli asset-import 真正落盘；article 走完素材闸门到 READY，has_candidate=True。"""
    env = pipeline_env
    trend = "t-s5-ready"
    src = tmp_path / "owned.png"
    src.write_bytes(png_bytes)

    # CLI 使用独立子目录，避免覆盖 pipeline_env 的临时 config/db/media。
    cli_root = tmp_path / "s5_cli"
    cli_cfg = _write_cli_config(cli_root)
    rc = main([
        "asset-import", "--config", cli_cfg,
        "--source-url", "https://self.example.com/owned.png",
        "--media-type", "image",
        "--rights", "owned",
        "--evidence", "自有拍摄，可用于图文配图",
        "--file", str(src),
        "--trend-id", trend,
    ])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "可进入发布候选" in out
    archived = [p for p in (cli_root / "media").rglob("*") if p.is_file()]
    assert len(archived) == 1
    assert archived[0].read_bytes() == png_bytes

    # 流水线在 pipeline_env 的临时库上走同一条 import_asset / archive_bytes 路径。
    imported = env["media"].import_asset(
        source_url="https://self.example.com/owned.png",
        media_type="image",
        trend_id=trend,
        rights_status="owned",
        license_evidence="自有拍摄，可用于图文配图",
        local_file=src,
        filename="owned.png",
        **owned_image_ledger,
    )
    assert imported.saved_file is True
    readiness = env["media"].readiness(trend)
    assert readiness.has_candidate is True
    assert env["media"].requires_media("article") is True
    assert "article" in list(env["media"].require_media_for)
    assert "video" in list(env["media"].require_media_for)

    task = seed(env["queue"], trend_id=trend)
    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)
    stored = env["queue"].get_task(task.task_id)
    assert outcome.ok is True
    assert outcome.final_status == READY
    assert outcome.media_ready is True
    assert stored.status == READY
    media_ready = (stored.payload or {}).get("media_readiness") or {}
    assert media_ready.get("has_candidate") is True
    cfg = env["config"]
    assert bool(getattr(getattr(cfg, "media", cfg), "download_enabled", False)) is False


def test_require_media_for_not_relaxed_article_still_blocked_without_asset(
    pipeline_env, seed
):
    env = pipeline_env
    assert env["media"].requires_media("article") is True
    task = seed(env["queue"], trend_id="t-s5-blocked")
    outcome = env["pipeline"].run_for_task(task.task_id, ARTICLE)
    assert outcome.ok is False
    assert outcome.stage == "media"
    assert outcome.final_status == QUALITY_PASSED
    assert env["queue"].get_task(task.task_id).status == QUALITY_PASSED
    assert env["media"].readiness("t-s5-blocked").has_candidate is False


def test_platform_cover_still_not_downloaded(pipeline_env, seed):
    env = pipeline_env
    task = seed(env["queue"], trend_id="t-s5-platform")
    env["pipeline"].run_for_task(task.task_id, ARTICLE)
    assets = env["registry"].list_by_trend("t-s5-platform")
    assert assets
    for asset in assets:
        assert asset.rights_status == "unknown"
        assert asset.local_path is None
        assert asset.publish_candidate is False
