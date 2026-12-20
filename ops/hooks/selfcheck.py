"""Empty self-check for D-069 staging (632cd35). No model calls, no spend, no out/ writes."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    from activation import require_live_hooks_path

    require_live_hooks_path(__file__)

ROOT = Path("/workspace/daily_run")
REPO = ROOT / "repo_632cd35"
STAGING = ROOT / "staging_632cd35"
HOOKS = STAGING / "hooks"
EXPECT_HEAD = "632cd35ad83fde7f1a51da406d760d068583a925"
FORBIDDEN = ROOT / "out" / "2026-12-04"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def main() -> int:
    sys.path.insert(0, str(REPO))
    sys.path.insert(0, str(HOOKS))
    head = (ROOT / "repo_632cd35.commit").read_text().strip()
    if head != EXPECT_HEAD:
        print(f"FAIL HEAD {head} != {EXPECT_HEAD}", file=sys.stderr)
        return 1

    os.chdir(REPO)
    from ttauto.config import load_config
    from ttauto.publisher.bundle import export_bundle, BundleRefused, AI_LABEL  # noqa: F401

    cfg_path = os.environ.get("TTAUTO_CONFIG", str(STAGING / "config.yaml"))
    cfg = load_config(cfg_path)
    fmt = str(getattr(getattr(cfg, "pipeline", None), "output_format", "") or "")
    if fmt != "weitoutiao":
        print(f"FAIL output_format={fmt!r} (expected weitoutiao)", file=sys.stderr)
        return 1
    assert cfg.is_dry_run
    assert getattr(cfg.llm, "thinking_type", None) == "disabled"
    if os.environ.get("TTAUTO_DB_ROLE") != "test":
        print("FAIL db_role", os.environ.get("TTAUTO_DB_ROLE"), file=sys.stderr)
        return 1
    dbp = Path(os.environ.get("TTAUTO_DB_PATH") or cfg.db_path).resolve()
    expect = Path("/workspace/daily_run/data/tasks.db").resolve()
    if dbp != expect:
        print("FAIL db_path", dbp, "!=", expect, file=sys.stderr)
        return 1
    if cfg.scheduler.enabled is not False:
        print("FAIL scheduler.enabled", cfg.scheduler.enabled, file=sys.stderr)
        return 1
    assert cfg.publisher.enabled is False
    assert cfg.media.download_enabled is False

    # Offline export_bundle in a temp dir (not under out/). Fake body 300–800, existing image, gate ok.
    img = ROOT / "out/2026-12-04/01/cover.png"
    if not img.is_file():
        # fallback: any registered rehearsal image
        img = next((ROOT / "repo_9a4361c/data/media").rglob("*.png"))
    lead = "国乒在混团世界杯上再下一城。"
    mid = "中国队以8比2战胜对手，取得系列赛连胜。赛场内外的准备工作扎实，队员状态稳定。"
    # pad with a third short paragraph to land in 300–800 and 2–4 paras (label is last)
    filler = "这是基于公开赛果整理的简述，便于读者快速了解当场要点。"
    body = lead + "\n\n" + mid
    while len(body) + 2 + len("本文由AI生成。") < 320:
        body += filler
    body = body + "\n\n" + "本文由AI生成。"
    if not (300 <= len(body) <= 800):
        print("FAIL synthetic body length", len(body), file=sys.stderr)
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="wtt_export_selfcheck_"))
    try:
        if FORBIDDEN.resolve() in tmp.resolve().parents or tmp.resolve() == FORBIDDEN.resolve():
            raise SystemExit("temp dir unexpectedly under forbidden out")
        content = {
            "title": lead,
            "body": body,
            "extra": {"output_format": "weitoutiao"},
        }
        gate = {"ok": True, "content_sha256": "deadbeef", "review_version": 1, "reasons": []}
        man = export_bundle(
            tmp, "probe", "01",
            task_id="selfcheck-fake",
            content=content,
            gate=gate,
            image_path=img,
            asset_id="fake-asset",
            source="selfcheck",
            source_url="https://example.invalid/selfcheck",
            status="READY",
        )
        dest = Path(man["dir"])
        names = sorted(p.name for p in dest.iterdir())
        info = {
            "tmp": str(tmp),
            "dir": str(dest),
            "files": names,
            "has_title_txt": "title.txt" in names,
            "char_count": man.get("char_count") or man.get("body_chars"),
            "format": man.get("format"),
            "lead": man.get("lead"),
        }
        if "title.txt" in names or "body.txt" not in names or "cover.png" not in names or "manifest.json" not in names:
            print("FAIL unexpected bundle layout", info, file=sys.stderr)
            return 1
        print("EXPORT_PROBE_OK", info)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if tmp.exists():
            print("WARN temp not removed", tmp, file=sys.stderr)

    print("STAGING_SELFCHECK_OK", {
        "head": head,
        "config": cfg_path,
        "output_format": fmt,
        "db_path": str(cfg.db_path),
        "db_role": os.environ.get("TTAUTO_DB_ROLE"),
        "mode": cfg.app.mode,
        "thinking_type": cfg.llm.thinking_type,
        "scheduler_enabled": cfg.scheduler.enabled,
        "publisher_enabled": cfg.publisher.enabled,
        "download_enabled": cfg.media.download_enabled,
        "export_bundle": "import_ok",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
