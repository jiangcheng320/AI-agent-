import json
import unittest
from unittest.mock import patch

from ops import deployment_preflight as deploy
import test_deployment_preflight


class StagingConfigTests(unittest.TestCase):
    def setUp(self):
        f = test_deployment_preflight.DeploymentTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        self.args = f.profile, f.root, f.state, f.sha
        self.output = f.state.with_name("isolated.yaml")

    def generate(self):
        return deploy.generate_staging_config(*self.args)

    def report(self):
        return deploy.preflight(*self.args, staging_config=self.output)

    def test_canonical_zero_business_and_preflight(self):
        before = (self.f.root / "config.yaml").read_bytes()
        raw = self.generate()
        self.assertEqual(raw, self.generate())
        doc = json.loads(raw)
        self.assertEqual(set(doc["limits"].values()), {0})
        self.assertEqual(doc["x_staging"]["source_commit"], self.f.sha)
        self.assertFalse(doc["llm"]["enabled"])
        self.assertFalse(doc["scheduler"]["collect_on_daily"])
        self.output.write_bytes(raw)
        r = self.report()
        self.assertEqual(r["status"], "PRECHECK_OK_NOT_AUTHORIZED")
        self.assertFalse(r["service_start_authorized"])
        self.assertEqual(before, (self.f.root / "config.yaml").read_bytes())
        self.assertEqual(list(self.f.state.iterdir()), [])

    def test_tamper_refused(self):
        doc = json.loads(self.generate())
        doc["publisher"]["enabled"] = True
        self.output.write_text(json.dumps(doc), encoding="utf-8")
        self.assertIn("CONFIGURATION_UNREADABLE_OR_INVALID", self.report()["blockers"])

    def test_node_profile_binding(self):
        self.output.write_bytes(self.generate())
        self.f.profile.update(mode="hybrid", role="worker")
        self.assertIn("CONFIGURATION_UNREADABLE_OR_INVALID", self.report()["blockers"])

    def test_dirty_source_and_nonempty_state(self):
        raw = self.generate()
        self.output.write_bytes(raw)
        (self.f.root / "config.yaml").write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.generate()
        self.assertIn("SOURCE_NOT_VERIFIED", self.report()["blockers"])
        (self.f.state / "existing").touch()
        with self.assertRaises(ValueError):
            self.generate()

    def test_refuses_config_inside_state_and_symlink(self):
        inside = self.f.state / "isolated.yaml"
        inside.write_bytes(self.generate())
        r = deploy.preflight(*self.args, staging_config=inside)
        self.assertIn("CONFIGURATION_UNREADABLE_OR_INVALID", r["blockers"])
        inside.unlink()
        target = self.output.with_name("target.yaml")
        target.write_bytes(self.generate())
        try:
            self.output.symlink_to(target)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege unavailable")
            raise
        self.assertIn("CONFIGURATION_UNREADABLE_OR_INVALID", self.report()["blockers"])

    def test_environment_override_remains_blocked(self):
        self.output.write_bytes(self.generate())
        with patch.dict("os.environ", {"TTAUTO_MODE": "publish"}):
            self.assertIn("RUNTIME_ENVIRONMENT_OVERRIDES_PRESENT", self.report()["blockers"])


if __name__ == "__main__":
    unittest.main()
