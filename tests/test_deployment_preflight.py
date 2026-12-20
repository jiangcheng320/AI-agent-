import contextlib
import io
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml
from ops import deployment_preflight as deploy
from ops.baseline_preflight import inspect


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "checkout"
        self.state = self.root.with_name("staging")
        self.root.mkdir()
        self.state.mkdir()
        self.profile = {"schema": "deployment-preflight-v1", "mode": "local", "role": "standalone",
                        "os": platform.system(), "min_free_mib": 1}
        self.config = {"app": {"mode": "dry_run", "log_dir": str(self.state / "logs")},
                       "database": {"path": str(self.state / "queue.sqlite")},
                       "publisher": {"enabled": False, "session_state": ""}, "scheduler": {"enabled": False},
                       "llm": {"enabled": False, "allow_local_model_config": False},
                       "media": {"dir": str(self.state / "media"), "download_enabled": False},
                       "quality": {"enabled": True, "network_verification": False, "audit_dir": str(self.state / "review")},
                       "pipeline": dict.fromkeys(("require_quality_check", "require_rights_check", "require_fact_check"), True),
                       "notify": {"enabled": False}, "official": {"enabled": False}, "news": {"enabled": False},
                       "collector": {"sources": [{"enabled": False}]},
                       "limits": {"daily_target": 3, "article_target": 1, "micro_post_target": 1, "video_target": 1}}
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.autocrlf", "false")
        (self.root / "requirements.txt").write_text("demo==1.0\n", encoding="utf-8")
        self.commit_config()
        self.env = patch.dict(os.environ, {k: "" for k in deploy.ENV_KEYS})
        self.env.start()
        self.addCleanup(self.env.stop)
        # Actual Git/file verification, synthetic installed-version lookup and venv flag.
        self.patches = [patch.object(deploy, "inspect", side_effect=lambda root, sha: inspect(root, sha, version=lambda _: "1.0")),
                        patch.object(deploy, "_venv", return_value=True)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.PIPE).decode().strip()

    def commit_config(self, raw=None):
        (self.root / "config.yaml").write_text(yaml.safe_dump(self.config) if raw is None else raw, encoding="utf-8")
        self.git("add", "config.yaml", "requirements.txt")
        self.git("commit", "-qm", "fixture config")
        self.sha = self.git("rev-parse", "HEAD")

    def report(self):
        return deploy.preflight(self.profile, self.root, self.state, self.sha)

    def test_all_modes_no_writes_no_authorization(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        for mode, roles in deploy.MODES.items():
            for role in roles:
                self.profile.update(mode=mode, role=role)
                r = self.report()
                self.assertEqual(r["status"], "PRECHECK_OK_NOT_AUTHORIZED")
                self.assertFalse(r["deployment_authorized"])
                self.assertFalse(r["service_start_authorized"])
                self.assertFalse(r["cross_host_deployment_verified"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()})
        self.assertEqual(list(self.state.iterdir()), [])

    def test_invalid_role_profile_and_paths(self):
        for field, bad in (("role", "worker"), ("min_free_mib", True), ("os", "Other"), ("mode", "other")):
            old = self.profile[field]
            self.profile[field] = bad
            with self.assertRaises(ValueError):
                self.report()
            self.profile[field] = old
        for state in (self.root, self.root.parent, Path("relative"), self.root / "missing"):
            with self.assertRaises(ValueError):
                deploy.preflight(self.profile, self.root, state, self.sha)

    def test_dirty_checkout_never_reads_config(self):
        (self.root / "config.yaml").write_text("changed", encoding="utf-8")
        with patch.object(deploy, "_configuration", side_effect=AssertionError("must not read")):
            r = self.report()
        self.assertIn("SOURCE_NOT_VERIFIED", r["blockers"])
        self.assertIsNone(r["configuration_blockers"])

    def test_config_blocks_quota_network_and_production_path(self):
        self.config["limits"].update(daily_target=15, article_target=10, micro_post_target=2, video_target=5)
        self.config["llm"]["enabled"] = True
        self.config["publisher"]["enabled"] = True
        self.config["database"]["path"] = "data/tasks.db"
        self.commit_config()
        r = self.report()
        for reason in ("DAILY_TARGET_MISMATCH_OR_INVALID", "LLM_ENABLED_MUST_BE_FALSE", "PUBLISHER_ENABLED_MUST_BE_FALSE", "DATABASE_PATH_NOT_STAGED"):
            self.assertIn(reason, r["blockers"])
        self.assertEqual(r["status"], "BLOCKED")

    def test_invalid_yaml_rejected(self):
        for raw in ("app: [", "app: {}\napp: {}\n", "a: &a {}\nb: *a\n"):
            self.commit_config(raw)
            self.assertIn("CONFIGURATION_UNREADABLE_OR_INVALID", self.report()["blockers"])

    def test_environment_os_disk_and_nonempty_blockers(self):
        (self.state / "existing.txt").write_text("keep", encoding="utf-8")
        self.profile["min_free_mib"] = 10**8
        self.profile["os"] = "Windows" if platform.system() == "Linux" else "Linux"
        with patch.dict(os.environ, {"TTAUTO_LLM_API_KEY": "secret-fixture"}), patch.object(deploy, "_venv", return_value=False):
            r = self.report()
        for reason in ("STAGING_DIRECTORY_NOT_EMPTY", "OS_MISMATCH", "INSUFFICIENT_FREE_SPACE", "ISOLATED_VENV_REQUIRED", "RUNTIME_ENVIRONMENT_OVERRIDES_PRESENT"):
            self.assertIn(reason, r["blockers"])
        self.assertNotIn("secret-fixture", json.dumps(r))
        self.assertEqual((self.state / "existing.txt").read_text(), "keep")

    def test_missing_dependency(self):
        with patch.object(deploy, "inspect", side_effect=lambda root, sha: inspect(root, sha, version=lambda _: "wrong")):
            r = self.report()
        self.assertIn("DEPENDENCIES_NOT_VERIFIED", r["blockers"])
        self.assertEqual(r["source_and_dependencies"]["dependencies"][0]["status"], "MISMATCH")

    def test_real_installed_dependency_metadata(self):
        from importlib.metadata import version
        installed = version("PyYAML")
        (self.root / "requirements.txt").write_text("PyYAML==" + installed + "\n", encoding="utf-8")
        self.commit_config()
        with patch.object(deploy, "inspect", inspect):
            r = self.report()
        self.assertEqual(r["source_and_dependencies"]["dependencies"][0]["installed"], installed)
        self.assertTrue(r["source_and_dependencies"]["dependencies_ok"])

    def test_linked_state_directory_refused(self):
        link = self.state.with_name("linked-state")
        try:
            link.symlink_to(self.state, target_is_directory=True)
        except OSError:
            self.skipTest("symbolic links unavailable")
        with self.assertRaises(ValueError):
            deploy.preflight(self.profile, self.root, link, self.sha)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_cli_and_duplicate_json(self):
        profile = self.state.with_name("profile.json")
        profile.write_text(json.dumps(self.profile), encoding="utf-8")
        argv = [str(profile), str(self.root), str(self.state), self.sha]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(deploy.main(argv), 0)
        self.assertFalse(json.loads(out.getvalue())["deployment_authorized"])
        profile.write_text('{"schema":"a","schema":"b"}', encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(deploy.main(argv), 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "INVALID_INPUT")


if __name__ == "__main__":
    unittest.main()
