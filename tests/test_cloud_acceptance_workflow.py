"""Check the explicit cloud acceptance workflow contract without starting it."""
import pathlib
import shutil
import sys
import re
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/cloud-business-acceptance.yml"


class CloudAcceptanceWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.job = self.workflow["jobs"]["collect"]
        self.steps = self.job["steps"]

    def test_no_automatic_main_or_periodic_execution(self):
        triggers = self.workflow["on"]
        self.assertEqual(set(triggers), {"workflow_dispatch", "push"})
        self.assertEqual(triggers["push"], {"branches": ["cloud-acceptance/once-153"],
                                            "paths": ["docs/cloud-acceptance/153.request"]})
        self.assertEqual(triggers["workflow_dispatch"]["inputs"]["approve_one_collection"]["default"], "false")
        self.assertIn("github.run_attempt == 1", self.job["if"])
        self.assertIn("inputs.approve_one_collection == true", self.job["if"])

    def test_resource_limits_and_permissions(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(self.job["runs-on"], "ubuntu-latest")
        self.assertEqual(self.job["timeout-minutes"], "10")
        self.assertEqual(self.steps[0]["with"]["persist-credentials"], "false")
        for step in self.steps:
            if "uses" in step:
                self.assertRegex(step["uses"], re.compile(r"^actions/[a-z-]+@[0-9a-f]{40}$"))

    def test_single_collection_only_and_no_credentials(self):
        commands = "\n".join(s.get("run", "") for s in self.steps)
        self.assertEqual(commands.count("-m ttauto.single_sports_collect"), 1)
        self.assertIn("--approve-one-collection", commands)
        self.assertIn("env -i", commands)
        self.assertNotIn("single_model_trial", commands)
        self.assertNotIn("secrets.", WORKFLOW.read_text())
        self.assertIn("--retries 0", commands)
        self.assertIn("-r requirements.txt", commands)
        self.assertNotIn("continue-on-error", WORKFLOW.read_text())

    def test_evidence_is_limited_and_retained_briefly(self):
        upload = self.steps[-1]["with"]
        self.assertEqual(upload["retention-days"], "1")
        paths = upload["path"].splitlines()
        self.assertTrue(all(p.startswith("${{ runner.temp }}/ttauto-") for p in paths))
        self.assertTrue(any(p.endswith("/collection-report.json") for p in paths))
        self.assertTrue(any(p.endswith("/tasks.db") for p in paths))
        self.assertNotIn(".env", upload["path"])

    @unittest.skipIf(sys.platform == "win32" and not shutil.which("bash"),
                     "Windows runner has no Bash for Linux workflow syntax validation")
    def test_shell_steps_parse(self):
        for step in self.steps:
            if "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
