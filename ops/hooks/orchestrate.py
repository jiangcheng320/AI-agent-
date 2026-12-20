"""Daily prepare orchestrator: up to 12 candidates, stop at 5 READY+gate ok. Glue only."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from activation import is_live_hooks_path, require_live_hooks_path  # noqa: E402
from capture_api import compute_spend  # noqa: E402
from candidate_order import validate_candidate_pack  # noqa: E402
from cost_snapshot import cost_stop_required, estimated_cost_delta, read_cost_snapshot  # noqa: E402
from task_guard import CostCapAbort, is_cost_cap, record_task_exception  # noqa: E402

ROOT = Path("/workspace/daily_run")
REPO = ROOT / "repo_632cd35"
HOOKS = ROOT / "hooks"
LOGS = ROOT / "logs"
TZ = ZoneInfo("Asia/Shanghai")
MAX_READY = 5
MAX_ATTEMPTS = 12
AI_LABEL = "本文由AI生成。"


def completion_exit_code(produced_count: int, stop_reason: str | None = None) -> int:
    """Return nonzero when the daily target was not reached.

    Exhausting the candidate pool is a valid stop condition for the loop, but
    it is not a successful completion when fewer than MAX_READY drafts passed
    the gate. Keep the cost-cap code stable for existing callers.
    """
    if stop_reason == "COST_CAP":
        return 2
    if produced_count < MAX_READY:
        return 3
    return 0


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def spend() -> dict:
    p = Path(os.environ.get("TTAUTO_API_CAPTURE", str(LOGS / "api_capture.json")))
    return read_cost_snapshot(p, compute_spend)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def last_json(text: str):
    """Read the final CLI object after text logs; never salvage a nested object."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("nonfinite JSON constant")

    # These CLI commands print a standalone object at column zero, after logs.
    # If that object is malformed, refuse rather than scan deeper for success.
    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.startswith("{"):
            try:
                data = json.loads("".join(lines[idx:]), object_pairs_hook=unique,
                                  parse_constant=invalid_constant)
            except (ValueError, TypeError, RecursionError):
                return None
            return data if isinstance(data, dict) else None
    return None


def run_captured(argv: list[str], stem: str) -> tuple[int, str, str]:
    if cost_stop_required(spend()):
        raise CostCapAbort()
    outp = LOGS / f"{stem}.out"
    errp = LOGS / f"{stem}.err"
    cmd = [sys.executable, str(HOOKS / "capture_api.py"), *argv]
    env = os.environ.copy()
    with outp.open("w", encoding="utf-8") as o, errp.open("w", encoding="utf-8") as e:
        proc = subprocess.run(cmd, stdout=o, stderr=e, env=env, cwd=str(REPO))
    out = outp.read_text(encoding="utf-8", errors="replace")
    err = errp.read_text(encoding="utf-8", errors="replace")
    return proc.returncode, out, err


def cap_hit(out: str, err: str) -> bool:
    blob = out + "\n" + err
    return "COST_CAP" in blob or "CostCapExceeded" in blob


def db_ro():
    path = os.environ["TTAUTO_DB_PATH"]
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def load_task(task_id: str) -> dict:
    c = db_ro()
    row = c.execute(
        "select task_id, status, title, source, source_url, payload_json, last_error from tasks where task_id=?",
        (task_id,),
    ).fetchone()
    c.close()
    if not row:
        return {}
    payload = json.loads(row[5] or "{}")
    return {
        "task_id": row[0],
        "status": row[1],
        "title": (payload.get("content") or {}).get("title") or row[2],
        "source": row[3],
        "source_url": row[4],
        "payload": payload,
        "last_error": row[6],
        "body": (payload.get("content") or {}).get("body") or "",
    }


def registered_image(task_id: str, payload: dict) -> tuple[str, str] | None:
    ids = list(payload.get("asset_ids") or [])
    art = payload.get("article_art") or {}
    ids.extend(art.get("publish_asset_ids") or [])
    # also illustration
    ill = (payload.get("illustration") or {}) if isinstance(payload.get("illustration"), dict) else {}
    if ill.get("asset_id"):
        ids.append(ill["asset_id"])
    extra = payload.get("extra") or {}
    if isinstance(extra, dict):
        if extra.get("asset_id"):
            ids.append(extra["asset_id"])
    ids = [str(x) for x in ids if x]
    c = db_ro()
    path = None
    aid = None
    if ids:
        for i in ids:
            row = c.execute("select asset_id, local_path from media_assets where asset_id=?", (i,)).fetchone()
            if row and row[1] and Path(row[1]).is_file():
                aid, path = row[0], row[1]
                break
    if path is None:
        # fallback: latest asset whose bind/trend equals task_id
        cols = [r[1] for r in c.execute("pragma table_info(media_assets)")]
        row = None
        if "trend_id" in cols:
            row = c.execute(
                "select asset_id, local_path from media_assets where trend_id=? or asset_id=? order by rowid desc",
                (task_id, task_id),
            ).fetchone()
        if row and row[1] and Path(row[1]).is_file():
            aid, path = row[0], row[1]
    c.close()
    if path:
        return aid, path
    return None


def resolve_out_dir() -> tuple[Path, str, Path]:
    """Return (out_root, date, day_dir). Refuse to touch out/2026-12-04 or overwrite an existing day dir."""
    out_root = Path(os.environ.get("TTAUTO_OUT_ROOT") or str(ROOT / "out")).resolve()
    date = str(os.environ.get("TTAUTO_OUT_DATE") or "").strip()
    if not date:
        date = datetime.now(TZ).strftime("%Y-%m-%d") + "-wtt"
    day_dir = (out_root / date).resolve()
    forbidden = (ROOT / "out" / "2026-12-04").resolve()
    if day_dir == forbidden or forbidden in day_dir.parents or day_dir == forbidden:
        raise SystemExit(f"拒绝写入 {forbidden}（12-04 长文产出只读）")
    try:
        day_dir.relative_to(forbidden)
        raise SystemExit(f"拒绝写入 {forbidden}（12-04 长文产出只读）")
    except ValueError:
        pass
    if day_dir.exists():
        raise SystemExit(f"输出目录已存在，拒绝覆盖：{day_dir}")
    return out_root, date, day_dir


def export_ready(task_id: str, dest: Path, gate: dict, attempt: dict,
                 *, out_root: Path, date: str, seq: str) -> dict:
    """D-069：本地调用 export_bundle（不发布、不联网）。dest 仅用于校验路径。"""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from ttauto.publisher.bundle import export_bundle, BundleRefused  # noqa: WPS433

    info = load_task(task_id)
    payload = info.get("payload") or {}
    content = dict(payload.get("content") or {})
    extra = dict(content.get("extra") or {}) if isinstance(content.get("extra"), dict) else {}
    if not extra.get("output_format"):
        extra["output_format"] = "weitoutiao"  # 仅内存副本，不写库
    content["extra"] = extra
    img = registered_image(task_id, payload)
    if not img:
        raise BundleRefused(f"没有已登记的配图文件：{task_id}")
    aid, src = img
    # export_bundle 在目标 seq 目录已存在且非空时失败关闭
    manifest = export_bundle(
        out_root, date, seq,
        task_id=task_id,
        content=content,
        gate=gate,
        image_path=src,
        asset_id=aid,
        source=str(info.get("source") or ""),
        source_url=str(info.get("source_url") or ""),
        status=str(info.get("status") or ""),
        timezone="Asia/Shanghai",
    )
    # 花费是编排记账，写在顶层，不改写传给 export_bundle 的 gate。
    # manifest.gate 使用本次 cq gate --json 的原始结果（不构造、不补 seal_kid）。
    manifest["cost_yuan"] = attempt.get("cost_yuan")
    manifest["spend_before"] = attempt.get("spend_before")
    manifest["spend_after"] = attempt.get("spend_after")
    manifest["source_url"] = info.get("source_url")
    manifest["gate"] = gate
    dest_written = Path(manifest.get("dir") or dest)
    payload = {k: v for k, v in manifest.items() if k != "dir"}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + chr(10)
    (dest_written / "manifest.json").write_text(text, encoding="utf-8")
    return manifest


def parse_gate(out: str) -> dict:
    data = last_json(out) or {}
    return data


def parse_cmd_results(out: str, *, wrapped=False) -> dict:
    data = last_json(out) or {}
    if wrapped:
        results = data.get("results")
        if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
            return {}
        return results[0]
    return data if "results" not in data else {}


def main() -> int:
    out_root, date, day_dir = resolve_out_dir()
    day = date
    cand_path = Path(os.environ.get("TTAUTO_CANDIDATES_JSON", str(LOGS / "candidates.json")))
    pack = json.loads(cand_path.read_text(encoding="utf-8"))
    try:
        candidates = validate_candidate_pack(pack, now=datetime.now(TZ))
    except ValueError as exc:
        print(f"REFUSE: candidate snapshot rejected: {exc}", file=sys.stderr)
        return 4
    attempts: list[dict] = []
    produced: list[dict] = []
    stop_reason = ""
    started = now_iso()

    for cand in candidates:
        before = spend()
        if cost_stop_required(before):
            stop_reason = "COST_CAP"
            break
        if len(produced) >= MAX_READY:
            break
        if len(attempts) >= MAX_ATTEMPTS:
            break
        tid = cand["task_id"]
        idx = len(attempts) + 1
        rec = {
            "attempt": idx,
            "task_id": tid,
            "title": cand.get("title"),
            "source": cand.get("source"),
            "source_url": cand.get("url") or cand.get("source_url"),
            "published_at": cand.get("published_at"),
            "d061_category": cand.get("d061_category"),
            "d061_scene": cand.get("d061_scene"),
            "body_len_source": cand.get("body_len"),
            "started_at": now_iso(),
            "spend_before": before.get("total_yuan"),
        }
        print(f"=== attempt {idx}/{MAX_ATTEMPTS} {tid[:8]} {cand.get('title')} ===", flush=True)

        try:
            # 1) generate
            rc, out, err = run_captured(
                [str(HOOKS / "run_generate_one.py"), tid, "article"],
                f"gen_{idx}_{tid[:8]}",
            )
            if cap_hit(out, err):
                rec.update(result="FAIL", stage="generate", reason="COST_CAP", rc=rc)
                attempts.append(rec)
                stop_reason = "COST_CAP"
                break
            gen = parse_cmd_results(out)
            info = load_task(tid)
            rec["generate"] = {
                "rc": rc,
                "status": info.get("status"),
                "reason": (gen.get("outcome") or gen).get("reason") if isinstance(gen, dict) else None,
                "error_codes": ((gen.get("outcome") or {}) if isinstance(gen, dict) else {}).get("error_codes"),
            }
            if (rc != 0 or gen.get("task_id") != tid or gen.get("task_status") != "QUALITY_PASSED"
                    or info.get("status") != "QUALITY_PASSED"):
                rec.update(result="FAIL", stage="generate", reason=info.get("last_error") or rec["generate"]["reason"] or f"status={info.get('status')}")
                rec["spend_after"] = spend().get("total_yuan")
                attempts.append(rec)
                continue

            # 2) revise (authorized whole-sentence deletion only; no-op is OK)
            rc, out, err = run_captured(
                ["main.py", "revise", tid, "--json"],
                f"revise_{idx}_{tid[:8]}",
            )
            if cap_hit(out, err):
                rec.update(result="FAIL", stage="revise", reason="COST_CAP", rc=rc)
                attempts.append(rec)
                stop_reason = "COST_CAP"
                break
            rev = parse_cmd_results(out, wrapped=True)
            rec["revise"] = {
                "rc": rc,
                "ok": rev.get("ok"),
                "status": rev.get("status"),
                "reason": rev.get("reason"),
                "revised": rev.get("revised"),
                "changes": rev.get("changes"),
                "c3_errors": rev.get("c3_errors"),
            }
            # continue if success, or no-op (no flagged sentences)
            reason = str(rev.get("reason") or "")
            noop_reason = "初审没有「推测当事实」标记，无需改稿，保持原状态"
            noop = (rc == 1 and rev.get("ok") is False and rev.get("task_id") == tid
                    and rev.get("status") == "QUALITY_PASSED" and rev.get("revised") is False
                    and type(rev.get("flagged_count")) is int and rev["flagged_count"] == 0
                    and rev.get("flagged_codes") == []
                    and (reason == noop_reason or reason.startswith(noop_reason + "：")))
            if not (rc == 0 and rev.get("task_id") == tid and rev.get("ok") is True) and not noop:
                rec.update(result="FAIL", stage="revise", reason=reason or f"revise rc={rc}")
                rec["spend_after"] = spend().get("total_yuan")
                attempts.append(rec)
                continue

            # 3) illustrate-promote
            rc, out, err = run_captured(
                ["main.py", "illustrate-promote", tid, "--json"],
                f"illust_{idx}_{tid[:8]}",
            )
            if cap_hit(out, err):
                rec.update(result="FAIL", stage="illustrate-promote", reason="COST_CAP", rc=rc)
                attempts.append(rec)
                stop_reason = "COST_CAP"
                break
            ill = parse_cmd_results(out, wrapped=True)
            rec["illustrate"] = {
                "rc": rc,
                "ok": ill.get("ok"),
                "status": ill.get("status"),
                "reason": ill.get("reason"),
                "promoted": ill.get("promoted"),
                "asset_id": (ill.get("illustration") or {}).get("asset_id"),
                "vision": ((ill.get("new_image_check") or {}).get("vision") or {}).get("code"),
            }
            info = load_task(tid)
            if not (rc == 0 and ill.get("task_id") == tid and ill.get("ok") is True and info.get("status") == "READY"):
                rec.update(result="FAIL", stage="illustrate-promote", reason=ill.get("reason") or info.get("last_error") or f"status={info.get('status')}")
                rec["spend_after"] = spend().get("total_yuan")
                attempts.append(rec)
                continue

            # 4) cq gate
            rc, out, err = run_captured(
                ["main.py", "cq", "gate", tid, "--json"],
                f"gate_{idx}_{tid[:8]}",
            )
            if cap_hit(out, err):
                rec.update(result="FAIL", stage="cq-gate", reason="COST_CAP", rc=rc)
                attempts.append(rec)
                stop_reason = "COST_CAP"
                break
            gate = parse_gate(out)
            rec["gate"] = {
                "rc": rc,
                "ok": gate.get("ok"),
                "reasons": gate.get("reasons") or [],
                "content_sha256": gate.get("content_sha256"),
                "review_version": gate.get("review_version"),
            }
            if (rc != 0 or gate.get("content_id") != tid or gate.get("trusted") is not True
                    or gate.get("ok") is not True):
                rec.update(result="FAIL", stage="cq-gate", reason="; ".join(gate.get("reasons") or [f"gate rc={rc}"]))
                rec["spend_after"] = spend().get("total_yuan")
                attempts.append(rec)
                continue

            # export via official export_bundle (local only)
            seq = f"{len(produced)+1:02d}"
            dest = day_dir / seq
            after = spend()
            rec["spend_after"] = after.get("total_yuan")
            rec["cost_yuan"] = estimated_cost_delta(rec["spend_before"], rec["spend_after"])
            if cost_stop_required(after) or rec["cost_yuan"] is None:
                raise CostCapAbort(rec)
            manifest = export_ready(tid, dest, gate, rec, out_root=out_root, date=date, seq=seq)
            rec.update(result="READY", stage="done", export_dir=str(dest), body_chars=manifest["body_chars"])
            attempts.append(rec)
            produced.append({
                "seq": seq,
                "task_id": tid,
                "title": manifest.get("title") or manifest.get("lead") or "",
                "source_url": manifest.get("source_url") or "",
                "source": (manifest.get("sources") or [{}])[0].get("source") if isinstance(manifest.get("sources"), list) and manifest.get("sources") else manifest.get("source") or "",
                "body_chars": manifest.get("body_chars") or manifest.get("char_count"),
                "dir": str(dest),
                "files": manifest.get("files"),
                "gate_ok": True,
                "content_sha256": gate.get("content_sha256"),
            })
            print(f"READY {seq} {manifest.get('title') or manifest.get('lead') or tid[:8]}", flush=True)
        except CostCapAbort as exc:
            rec = exc.rec or rec
            rec["result"] = "FAIL"
            rec["reason"] = "COST_CAP"
            rec.setdefault("spend_after", spend().get("total_yuan"))
            attempts.append(rec)
            stop_reason = "COST_CAP"
            break
        except Exception as exc:  # noqa: BLE001 — 单条异常不中止整次日跑；费用上限除外
            if is_cost_cap(exc):
                rec = record_task_exception(rec, exc, stage="cost_cap")
                rec["reason"] = "COST_CAP"
                rec["spend_after"] = spend().get("total_yuan")
                attempts.append(rec)
                stop_reason = "COST_CAP"
                break
            rec = record_task_exception(rec, exc, stage="exception")
            rec["spend_after"] = spend().get("total_yuan")
            attempts.append(rec)
            print(f"FAIL exception {type(exc).__name__} {tid[:8]}", flush=True)
            continue

    spent = spend()
    if cost_stop_required(spent):
        stop_reason = "COST_CAP"
    summary = {
        "day": day,
        "timezone": "Asia/Shanghai",
        "started_at": started,
        "finished_at": now_iso(),
        "target_ready": MAX_READY,
        "max_attempts": MAX_ATTEMPTS,
        "produced_count": len(produced),
        "attempt_count": len(attempts),
        "eligible_pool": len(candidates),
        "collected_total": pack.get("total"),
        "stop_reason": stop_reason or ("target_met" if len(produced) >= MAX_READY else "pool_or_limit_exhausted"),
        "cost": spent,
        "cost_cap_yuan": spent.get("cap_yuan"),
        "produced": produced,
        "attempts": attempts,
        "note": "dry_run 备稿；未发布；Publisher/调度器未启动",
    }
    # A stopped run may have no exported drafts and therefore no output dir.
    # Never overwrite an existing summary.
    day_dir.mkdir(parents=True, exist_ok=True)
    with (day_dir / "summary.json").open("x", encoding="utf-8") as out:
        out.write(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    print(json.dumps({"produced_count": len(produced), "attempts": len(attempts), "cost": spent.get("total_yuan"), "stop": summary["stop_reason"]}, ensure_ascii=False))
    return completion_exit_code(len(produced), stop_reason)


if __name__ == "__main__":
    require_live_hooks_path(__file__)
    raise SystemExit(main())
