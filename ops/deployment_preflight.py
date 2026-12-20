"""Read-only deployment precheck for a new, isolated staging node; never install or start."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

from ops.baseline_preflight import inspect

MODES = {"local": ("standalone",), "cloud": ("standalone",), "hybrid": ("coordinator", "worker")}
PROFILE_KEYS = {"schema", "mode", "role", "os", "min_free_mib"}
MAX_CONFIG_BYTES = 1024 * 1024
ENV_KEYS = ("TTAUTO_MODE", "TTAUTO_TIMEZONE", "TTAUTO_LOG_LEVEL", "TTAUTO_DB_ROLE", "TTAUTO_DB_PATH", "TTAUTO_DB_ALLOW_PRODUCTION",
            "TTAUTO_DB_ALLOW_UNMARKED", "TTAUTO_IMAGE_PAID_CALLS_AUTHORIZED",
            "TTAUTO_LLM_API_KEY", "TTAUTO_LLM_BASE_URL", "TTAUTO_LLM_MODEL")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate profile key")
        result[key] = value
    return result


def _invalid(value):
    raise ValueError("invalid JSON constant")


def _profile(doc):
    if not isinstance(doc, dict) or set(doc) != PROFILE_KEYS or doc["schema"] != "deployment-preflight-v1":
        raise ValueError("invalid deployment profile")
    mode = doc["mode"]
    if not isinstance(mode, str) or mode not in MODES or doc["role"] not in MODES[mode]:
        raise ValueError("invalid mode or node role")
    if doc["os"] not in ("Windows", "Linux"):
        raise ValueError("unsupported target OS")
    if type(doc["min_free_mib"]) is not int or not 1 <= doc["min_free_mib"] <= 10**8:
        raise ValueError("invalid disk requirement")
    return doc


def _directory(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("explicit absolute directory required")
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise ValueError("linked deployment directory refused")
    if not path.is_dir():
        raise ValueError("existing directory required")
    return path.resolve(strict=True)


def _venv():
    if sys.prefix == sys.base_prefix:
        return False
    try:
        lines = (Path(sys.prefix) / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return [s.split("=", 1)[1].strip().lower() for s in lines
            if "=" in s and s.split("=", 1)[0].strip().lower() == "include-system-site-packages"] == ["false"]


def _configuration(root, state, raw=None):
    """Inspect only a source-verified config; do not instantiate the app or load .env."""
    import yaml

    class Loader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValueError("aliases not permitted in staging config")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            result = {}
            for k, v in node.value:
                key = self.construct_object(k, deep=deep)
                if not isinstance(key, str) or key in result:
                    raise ValueError("invalid or duplicate config key")
                result[key] = self.construct_object(v, deep=deep)
            return result

    if raw is None:
        with (root / "config.yaml").open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError("oversized configuration")
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=Loader)
    except yaml.YAMLError as exc:
        raise ValueError("invalid YAML configuration") from exc
    if not isinstance(doc, dict):
        raise ValueError("invalid configuration")
    def value(section, key):
        item = doc.get(section)
        return item.get(key) if isinstance(item, dict) else None
    blockers = []
    if value("app", "mode") != "dry_run":
        blockers.append("DRY_RUN_REQUIRED")
    for section, key in (("publisher", "enabled"), ("scheduler", "enabled"), ("llm", "enabled"),
                         ("llm", "allow_local_model_config"), ("media", "download_enabled"),
                         ("notify", "enabled"), ("official", "enabled"), ("news", "enabled"),
                         ("quality", "network_verification")):
        if value(section, key) is not False:
            blockers.append(section.upper() + "_" + key.upper() + "_MUST_BE_FALSE")
    if value("publisher", "session_state") != "":
        blockers.append("PUBLISHER_SESSION_MUST_BE_EMPTY")
    if value("quality", "enabled") is not True or any(value("pipeline", k) is not True for k in
            ("require_quality_check", "require_rights_check", "require_fact_check")):
        blockers.append("REVIEW_GUARDS_REQUIRED")
    sources = value("collector", "sources")
    if not isinstance(sources, list) or any(not isinstance(x, dict) or x.get("enabled") is not False for x in sources):
        blockers.append("COLLECTION_MUST_BE_DISABLED")
    counts = [value("limits", k) for k in ("daily_target", "article_target", "micro_post_target", "video_target")]
    if any(type(n) is not int or n < 0 for n in counts) or counts[0] != sum(counts[1:]):
        blockers.append("DAILY_TARGET_MISMATCH_OR_INVALID")
    # These paths are proposals for a new workspace, not permission to create or write.
    for section, key, target in (("database", "path", "queue.sqlite"), ("app", "log_dir", "logs"),
                                 ("media", "dir", "media"), ("quality", "audit_dir", "review")):
        raw_path = value(section, key)
        if not isinstance(raw_path, str) or not raw_path or not Path(raw_path).is_absolute() or Path(raw_path).resolve() != state / target:
            blockers.append(section.upper() + "_" + key.upper() + "_NOT_STAGED")
    return blockers


def _staging_bytes(profile, state, commit):
    """Canonical zero-business configuration, independent of production settings."""
    doc = {
        "x_staging": {"schema": "isolated-config-v1", "source_commit": commit, "profile": profile},
        "app": {"mode": "dry_run", "log_dir": str(state / "logs")},
        "database": {"path": str(state / "queue.sqlite")},
        "collector": {"sources": []},
        "official": {"enabled": False, "sources": []},
        "news": {"enabled": False, "sources": []},
        "limits": dict.fromkeys(("daily_target", "article_target", "micro_post_target", "video_target", "publish_daily_cap"), 0),
        "llm": {"enabled": False, "allow_local_model_config": False, "base_url": "", "model": "", "forbid_unverified_specifics": True},
        "media": {"dir": str(state / "media"), "download_enabled": False, "default_license": "unknown"},
        "pipeline": dict.fromkeys(("require_quality_check", "require_rights_check", "require_fact_check"), True),
        "scheduler": {"enabled": False, "collect_on_daily": False, "collect_enabled": False, "max_model_calls_per_run": 0},
        "publisher": {"enabled": False, "session_state": "", "verify_after_publish": True},
        "quality": {"enabled": True, "network_verification": False, "audit_dir": str(state / "review"),
                    "require_ai_label": True, "high_risk_requires_human": True},
        "notify": {"enabled": False, "webhook_url": ""},
    }
    return (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def generate_staging_config(profile, checkout, state_root, commit):
    """Return bytes only after verifying the source; never write or load application code."""
    profile = _profile(profile)
    root, state = _directory(checkout), _directory(state_root)
    if root == state or root in state.parents or state in root.parents or next(state.iterdir(), None) is not None:
        raise ValueError("new disjoint empty staging directory required")
    if profile["os"] != platform.system():
        raise ValueError("target OS must match current host")
    if not inspect(root, commit)["source_ok"]:
        raise ValueError("source not verified")
    return _staging_bytes(profile, state, commit)


def _read_staging_config(path, root, state):
    path = Path(path)
    parent = _directory(path.parent)
    path = parent / path.name
    if (path.is_symlink() or not path.is_file() or root in path.parents or state in path.parents):
        raise ValueError("external regular staging configuration required")
    with path.open("rb") as stream:
        return stream.read(MAX_CONFIG_BYTES + 1)


def preflight(profile, checkout, state_root, commit, *, staging_config=None):
    profile = _profile(profile)
    root, state = _directory(checkout), _directory(state_root)
    if root == state or root in state.parents or state in root.parents:
        raise ValueError("checkout and staging directory must be disjoint")
    blockers = []
    if next(state.iterdir(), None) is not None:
        blockers.append("STAGING_DIRECTORY_NOT_EMPTY")
    actual_os = platform.system()
    if actual_os != profile["os"]:
        blockers.append("OS_MISMATCH")
    if sys.version_info[:2] != (3, 13):
        blockers.append("PYTHON_313_REQUIRED")
    if not _venv():
        blockers.append("ISOLATED_VENV_REQUIRED")
    free = shutil.disk_usage(state).free // (1024 * 1024)
    if free < profile["min_free_mib"]:
        blockers.append("INSUFFICIENT_FREE_SPACE")
    if any(os.environ.get(k) for k in ENV_KEYS):
        blockers.append("RUNTIME_ENVIRONMENT_OVERRIDES_PRESENT")
    source = inspect(root, commit)
    if not source["source_ok"]:
        blockers.append("SOURCE_NOT_VERIFIED")
    if not source["dependencies_ok"]:
        blockers.append("DEPENDENCIES_NOT_VERIFIED")
    config_blockers = None
    if source["source_ok"]:
        try:
            if staging_config is None:
                config_blockers = _configuration(root, state)
            else:
                raw = _read_staging_config(staging_config, root, state)
                if raw != _staging_bytes(profile, state, commit):
                    raise ValueError("staging configuration differs from canonical plan")
                config_blockers = _configuration(root, state, raw)
        except (ImportError, OSError, ValueError, TypeError, RecursionError, OverflowError):
            blockers.append("CONFIGURATION_UNREADABLE_OR_INVALID")
        else:
            blockers.extend(config_blockers)
    return {"schema": "deployment-preflight-report-v1", "mode": profile["mode"], "role": profile["role"],
            "target_os": profile["os"], "observed_os": actual_os, "free_mib": free,
            "configuration_source": "tracked_default" if staging_config is None else "external_canonical_staging",
            "source_and_dependencies": source, "configuration_blockers": config_blockers,
            "blockers": blockers, "status": "BLOCKED" if blockers else "PRECHECK_OK_NOT_AUTHORIZED",
            "read_only": True, "network_isolation_verified": False, "credential_isolation_verified": False,
            "cross_host_deployment_verified": False, "deployment_authorized": False, "service_start_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("profile", "checkout", "state_root"):
        parser.add_argument(name, type=Path)
    parser.add_argument("commit")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--emit-staging-config", action="store_true")
    group.add_argument("--staging-config", type=Path)
    args = parser.parse_args(argv)
    try:
        with args.profile.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("profile too large")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
        if args.emit_staging_config:
            raw = generate_staging_config(doc, args.checkout, args.state_root, args.commit)
            sys.stdout.buffer.write(raw)
            return 0
        result = preflight(doc, args.checkout, args.state_root, args.commit, staging_config=args.staging_config)
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"status": "INVALID_INPUT", "deployment_authorized": False}),
              file=sys.stderr if args.emit_staging_config else sys.stdout)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
