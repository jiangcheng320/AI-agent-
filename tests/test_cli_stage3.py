"""阶段 3 CLI 命令测试：assets / asset-import / generate 的守门行为。

全部离线：generate 只在「模型不可用 / 非 dry_run」这两种守门分支上断言，
绝不触发真实网络调用。
"""
from __future__ import annotations

import json

from ttauto.cli import EXIT_ERROR, EXIT_OK, main


def _write_config(tmp_path, *, mode: str = "dry_run", llm_block: str = "") -> str:
    """写一份指向临时目录的完整配置（db 与 media 都落在 tmp，避免污染项目目录）。"""
    db = (tmp_path / "tasks.db").as_posix()
    media_dir = (tmp_path / "media").as_posix()
    text = f"""
app:
  mode: {mode}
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
publisher:
  enabled: false
{llm_block}
"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    return str(cfg)


# ----------------------------------------------------------------- assets
def test_assets_json_on_empty(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    assert main(["assets", "--config", cfg, "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 0
    assert payload["publish_candidates"] == 0


def test_assets_table_output(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    assert main(["assets", "--config", cfg]) == EXIT_OK
    out = capsys.readouterr().out
    assert "素材登记状态" in out
    assert "素材总数" in out


# ----------------------------------------------------------- asset-import
def test_asset_import_unknown_rights_is_link_only(tmp_path, capsys):
    cfg = _write_config(tmp_path)
    rc = main([
        "asset-import", "--config", cfg,
        "--source-url", "https://cdn.example.com/x.jpg",
        "--media-type", "image",
    ])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "SKIPPED_NO_RIGHTS" in out
    assert "不进入发布候选" in out
    # 未授权 → 不得在 tmp/media 下写任何文件
    media_dir = tmp_path / "media"
    assert not media_dir.exists() or not any(p.is_file() for p in media_dir.rglob("*"))


def test_asset_import_owned_with_file_becomes_candidate(tmp_path, png_bytes, capsys):
    cfg = _write_config(tmp_path)
    src = tmp_path / "mine.png"
    src.write_bytes(png_bytes)

    rc = main([
        "asset-import", "--config", cfg,
        "--source-url", "https://self.example.com/mine.png",
        "--media-type", "image",
        "--rights", "owned",
        "--evidence", "自有拍摄",
        "--file", str(src),
    ])
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert "VERIFIED" in out
    assert "可进入发布候选" in out

    archived = [p for p in (tmp_path / "media").rglob("*") if p.is_file()]
    assert len(archived) == 1
    assert archived[0].read_bytes() == png_bytes


def test_asset_import_then_assets_counts(tmp_path, png_bytes, capsys):
    cfg = _write_config(tmp_path)
    src = tmp_path / "mine.png"
    src.write_bytes(png_bytes)

    main(["asset-import", "--config", cfg,
          "--source-url", "https://self.example.com/mine.png",
          "--media-type", "image", "--rights", "owned", "--file", str(src)])
    capsys.readouterr()

    assert main(["assets", "--config", cfg, "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 1
    assert payload["publish_candidates"] == 1
    assert payload["by_rights_status"]["owned"] == 1


# --------------------------------------------------------------- generate
def test_generate_blocked_when_model_disabled(tmp_path, capsys):
    cfg = _write_config(tmp_path, llm_block="llm:\n  enabled: false\n")
    rc = main(["generate", "--config", cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "BLOCKED" in err


def test_generate_refuses_publish_mode(tmp_path, capsys):
    cfg = _write_config(tmp_path, mode="publish", llm_block="llm:\n  enabled: false\n")
    rc = main(["generate", "--config", cfg])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "只允许 dry_run" in err


def test_generate_allow_publish_flag_now_reaches_model_guard(tmp_path, capsys):
    # 显式放行 publish，但模型仍禁用 → 应停在模型守门（仍不触网）
    cfg = _write_config(tmp_path, mode="publish", llm_block="llm:\n  enabled: false\n")
    rc = main(["generate", "--config", cfg, "--allow-publish"])
    err = capsys.readouterr().err
    assert rc == EXIT_ERROR
    assert "BLOCKED" in err
