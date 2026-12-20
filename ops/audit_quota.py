"""Read-only V2 quota preflight; never imports runtime code or reads credentials."""
import argparse
import ast
import json
from pathlib import Path

import yaml

FIELDS = ("daily_target", "article_target", "micro_post_target", "video_target", "publish_daily_cap")


def count(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid nonnegative integer: {name}")
    return value


def audit(config, source):
    limits = config.get("limits") if isinstance(config, dict) else None
    if not isinstance(limits, dict):
        raise ValueError("missing limits mapping")
    values = {k: count(limits.get(k), k) for k in FIELDS}
    constants = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in ("MAX_READY", "MAX_ATTEMPTS"):
                    if target.id in constants or not isinstance(node.value, ast.Constant):
                        raise ValueError(f"ambiguous legacy constant: {target.id}")
                    constants[target.id] = count(node.value.value, target.id)
    if set(constants) != {"MAX_READY", "MAX_ATTEMPTS"}:
        raise ValueError("missing legacy constants")
    total = sum(values[k] for k in FIELDS[1:4])
    issues = []
    if total != values["daily_target"]:
        issues.append("DAILY_TARGET_MISMATCH")
    if constants["MAX_READY"] > constants["MAX_ATTEMPTS"]:
        issues.append("LEGACY_ATTEMPTS_BELOW_READY")
    return {"status": "CONFLICT" if issues else "CONSISTENT_CHECKED_FIELDS",
            "issues": issues, "configured_targets": values, "sum_type_targets": total,
            "legacy_micro_post_batch": constants,
            "note": "Draft targets and real publication cap are independent; legacy batch is not an all-format daily quota."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="explicit isolated checkout")
    args = parser.parse_args(argv)
    try:
        root = args.root
        report = audit(yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")),
                       (root / "ops/hooks/orchestrate.py").read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError, yaml.YAMLError, RecursionError):
        print(json.dumps({"status": "INVALID_INPUT", "issues": ["UNREADABLE_OR_INVALID_QUOTA_SOURCE"]}))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["issues"]))


if __name__ == "__main__":
    raise SystemExit(main())
