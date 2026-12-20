#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""V3.3.1 §六：素材授权隔离的**真库真数据**核验。

对库里那 5 条 ``rights_status=unknown`` 的素材逐条实测，回答四件事：

1. **CDN 可访问 ≠ 获得授权** —— 真的发 HTTP 请求把字节取回来，
   证明"文件拿得到"，同时证明"授权状态依然是 unknown"。
   （不落盘：字节只进内存算哈希，避免在项目里留下未授权素材副本。）
2. **UNKNOWN 不进发布候选** —— 读 ``publish_candidate`` 属性实测。
3. **无授权文件不许变 VERIFIED** —— 跑一遍 ``license_checker``，
   看它给出的 finding 与最终 status。
4. **哈希绑定** —— 对取回的字节算 sha256，验证
   ① 没有授权记录 → ``NO_RECORD``；
   ② 另外用一对临时文件演示"授权后被换文件" → ``HASH_MISMATCH``。

状态一律**只读**：本脚本不 UPDATE 任何一行，不改 ``rights_status``/``verification_status``。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import ssl
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_quality import license_binding as lb  # noqa: E402
from content_quality import license_checker  # noqa: E402
from content_quality.models import ReviewContext  # noqa: E402
from ttauto.media.registry import MediaAssetRecord  # noqa: E402
from ttauto.writer import ContentDraft  # noqa: E402

TZ = timezone(timedelta(hours=8))
DB = ROOT / "data" / "tasks.db"
OUT = ROOT / "reports" / "v331_license_gate.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _ssl_ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where()), "certifi"
    except Exception:
        try:
            return ssl.create_default_context(), "system"
        except Exception:
            return ssl._create_unverified_context(), "UNVERIFIED"


SSL_CTX, SSL_SOURCE = _ssl_ctx()


def probe_cdn(url: str, timeout: int = 12) -> dict:
    """真实 GET，只读前 256KB。**不写磁盘。**"""
    out = {"url": url, "attempted_at": datetime.now(TZ).isoformat(timespec="seconds"),
           "http_status": 0, "content_type": "", "bytes_read": 0,
           "sha256_of_bytes": "", "accessible": False, "error": ""}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        kwargs = {"timeout": timeout}
        if SSL_CTX is not None:
            kwargs["context"] = SSL_CTX
        with urllib.request.urlopen(req, **kwargs) as resp:
            data = resp.read(256 * 1024)
            out["http_status"] = int(getattr(resp, "status", 0) or 0)
            out["content_type"] = str(resp.headers.get("Content-Type") or "")
            out["bytes_read"] = len(data)
            out["sha256_of_bytes"] = hashlib.sha256(data).hexdigest()
            out["accessible"] = bool(data)
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def load_assets() -> list:
    conn = sqlite3.connect(f"file:{DB}?immutable=1", uri=True)   # D-034
    conn.row_factory = sqlite3.Row
    rows = [MediaAssetRecord.from_row(r) for r in
            conn.execute("select * from media_assets order by created_at")]
    conn.close()
    return rows


def ctx_for(asset) -> ReviewContext:
    draft = ContentDraft(content_type="article", title="素材授权核验样本",
                         body="正文" * 200, summary="摘要", tags=["观察"],
                         generated_by="llm:test")
    return ReviewContext(
        content_id="c-license", content_type="article", version=1, draft=draft,
        topic={"title": "素材授权核验样本", "source_url": asset.source_url,
               "collected_at": datetime.now(TZ).isoformat(timespec="seconds")},
        assets=[asset], media_required=True, media_ready=asset.file_present,
        requires_image=True, extra={"ai_label_applied": True})


def swap_demo() -> dict:
    """用一对临时文件演示"授权后换文件"能被抓到。

    临时文件写在系统临时目录，**不落在项目数据目录里**。
    """
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "asset.jpg"
        p.write_bytes(b"original-authorized-bytes")

        class _A:
            asset_id = "demo-swap"
            local_path = str(p)
            payload: dict = {}

        a = _A()
        sha0 = lb.compute_sha256(p)
        a.payload = {"authorization": {
            "asset_id": a.asset_id, "sha256": sha0,
            "rights_status": "owned", "license_evidence": "自有素材",
            "evidence_ref": "合同编号 HT-DEMO-001",
            "authorized_at": "2026-10-01", "authorizer": "内容运营组"}}
        before = lb.verify_binding(a).to_dict()

        p.write_bytes(b"swapped-after-authorization")     # 换文件
        after = lb.verify_binding(a).to_dict()
    return {
        "note": "同一 asset_id、同一授权记录，文件被替换后绑定校验必须失败",
        "before_swap": {"state": before["state"], "trusted": before["trusted"]},
        "after_swap": {"state": after["state"], "trusted": after["trusted"],
                       "record_sha256": after["record_sha256"][:16],
                       "file_sha256": after["file_sha256"][:16]},
        "detected": after["state"] == lb.HASH_MISMATCH,
    }


def main() -> int:
    assets = load_assets()
    records = []
    for a in assets:
        probe = probe_cdn(a.source_url) if a.source_url else {
            "accessible": False, "error": "no source_url"}
        binding = lb.verify_binding(a)
        lic = license_checker.check(ctx_for(a))
        codes = sorted({f.code for f in lic.findings})
        records.append({
            "asset_id": a.asset_id,
            "trend_id": a.trend_id,
            "media_type": a.media_type,
            "source_platform": a.source_platform,
            "state": {
                "rights_status": a.rights_status,
                "verification_status": a.verification_status or "(空)",
                "download_status": a.download_status,
                "file_present": a.file_present,
                "sha256": a.sha256 or "(空)",
                "license_evidence": a.license_evidence or "(空)",
                "usage_restrictions": a.usage_restrictions or "(空)",
                "publish_candidate": a.publish_candidate,
            },
            "cdn_probe": probe,
            "cdn_accessible_but_not_authorized": {
                "cdn_accessible": probe.get("accessible", False),
                "rights_status": a.rights_status,
                "is_contradiction": bool(probe.get("accessible")) and
                                    a.rights_status not in ("owned", "licensed",
                                                            "public_domain", "cc0"),
            },
            "authorization_binding": binding.to_dict(),
            "license_check": {"status": lic.status, "codes": codes,
                              "releasing_assets": lic.data.get("releasing_assets")},
        })

    unknown = [r for r in records if r["state"]["rights_status"] == "unknown"]
    summary = {
        "assets_total": len(records),
        "unknown_total": len(unknown),
        "unknown_still_unknown": sum(1 for r in unknown
                                     if r["state"]["rights_status"] == "unknown"),
        "unknown_in_publish_candidates": sum(1 for r in unknown
                                            if r["state"]["publish_candidate"]),
        "cdn_accessible_count": sum(1 for r in records
                                    if r["cdn_probe"].get("accessible")),
        "cdn_accessible_but_unauthorized": sum(
            1 for r in records
            if r["cdn_accessible_but_not_authorized"]["is_contradiction"]),
        "binding_states": {
            s: sum(1 for r in records if r["authorization_binding"]["state"] == s)
            for s in (lb.BOUND_OK, lb.HASH_MISMATCH, lb.NO_RECORD,
                      lb.UNBOUND_RECORD, lb.HASH_UNAVAILABLE)},
        "license_fail": sum(1 for r in records
                            if r["license_check"]["status"] == "FAIL"),
        "any_publish_candidate": sum(1 for r in records
                                     if r["state"]["publish_candidate"]),
        "tls_source": SSL_SOURCE,
    }
    payload = {
        "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        "db": str(DB.relative_to(ROOT)),
        "db_opened_immutable": True,
        "note": ("只读核验：本脚本不 UPDATE 任何行。CDN 字节只进内存算哈希，"
                 "不落盘，避免在项目里保留未授权素材副本。"),
        "summary": summary,
        "swap_detection_demo": swap_demo(),
        "assets": records,
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 74)
    print("V3.3.1 §六 素材授权隔离核验（真库）")
    print("=" * 74)
    print(f"素材 {summary['assets_total']} 条，其中 unknown {summary['unknown_total']} 条")
    print(f"unknown 仍是 unknown：{summary['unknown_still_unknown']}/"
          f"{summary['unknown_total']}")
    print(f"unknown 进入发布候选：{summary['unknown_in_publish_candidates']} 条")
    print(f"CDN 可访问：{summary['cdn_accessible_count']} 条；"
          f"其中『可访问但未授权』：{summary['cdn_accessible_but_unauthorized']} 条")
    print(f"授权绑定状态：{json.dumps(summary['binding_states'], ensure_ascii=False)}")
    print(f"授权检查 FAIL：{summary['license_fail']}/{summary['assets_total']} 条")
    demo = payload["swap_detection_demo"]
    print(f"换文件检测：{demo['before_swap']['state']} → {demo['after_swap']['state']}"
          f"（detected={demo['detected']}）")
    print()
    for r in records:
        print(f"  {r['asset_id'][:8]} {r['media_type']:<6} "
              f"rights={r['state']['rights_status']:<8} "
              f"publish_candidate={r['state']['publish_candidate']!s:<5} "
              f"cdn={(r['cdn_probe'].get('http_status') or r['cdn_probe'].get('error','')[:18])!s:<20} "
              f"binding={r['authorization_binding']['state']}")
    print()
    print(f"→ {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
