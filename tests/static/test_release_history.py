"""Isolate historical evaluation inputs from release-candidate inputs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from validate_repository import check_scenario_provenance, check_scenarios  # noqa: E402


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.id = "l1-small-project"
        self.scenario = Path("tests/scenarios") / self.id
        for part in ("skill", "tests/scenarios"):
            shutil.copytree(ROOT / part, self.root / part)
        self.manifest = json.loads((self.root / self.scenario / "scenario.json").read_text())
        self.run = self.scenario / "runs" / self.manifest["release_run"]
        self.result = json.loads((self.root / self.run / "result.json").read_text())
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "test@example.invalid")
        self.git("add", ".")
        self.git("commit", "-qm", "initial evaluation inputs")
        self.result["provenance"]["source_commit"] = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def check(self):
        issues = []
        check_scenario_provenance(
            self.root, self.id, self.manifest, self.result, self.run / "result.json",
            self.root / self.run / "response.md", issues,
        )
        return {issue.code for issue in issues}

    def test_historical_inputs_are_bound_to_the_recorded_revision(self):
        self.assertEqual(set(), self.check())
        (self.root / self.scenario / "prompt.md").write_text("A new evaluation")
        self.git("commit", "-qam", "new input")
        self.assertIn("RELEASE_HASH_MISMATCH", self.check())
        self.manifest["release_run"] = "next-release"
        self.assertEqual(set(), self.check())
        self.result["provenance"]["source_commit"] = self.git("rev-parse", "HEAD")
        self.assertIn("RELEASE_HASH_MISMATCH", self.check())

    def test_historical_response_and_isolation_still_verified(self):
        self.manifest["release_run"] = "next-release"
        self.result["provenance"]["isolation"]["evaluator_bundle_sha256"] = "a" * 64
        self.assertIn("RELEASE_HASH_MISMATCH", self.check())
        (self.root / self.run / "response.md").write_text("Changed response")
        self.assertIn("RELEASE_HASH_MISMATCH", self.check())

    def test_unavailable_historical_revision_is_not_treated_as_current(self):
        self.manifest["release_run"] = "next-release"
        self.result["provenance"]["source_commit"] = "f" * 40
        self.assertIn("RELEASE_PROVENANCE_COMMIT", self.check())

    def test_bad_scenario_fields_are_diagnostics(self):
        for field, value in [("hard_gates", None), ("hard_gates", [[]]),
                             ("prompt", "../l2-team-project/prompt.md"), ("fixture", "prompt.md")]:
            with self.subTest(field=field):
                manifest = {**self.manifest, field: value}
                (self.root / self.scenario / "scenario.json").write_text(json.dumps(manifest))
                issues = []
                check_scenarios(self.root, issues)
                self.assertTrue(issues)

    def test_infinite_and_fractional_telemetry_is_invalid(self):
        for value in (1.7, True, float("inf")):
            with self.subTest(value=value):
                self.result["provenance"]["usage"]["input_tokens"] = value
                self.assertIn("RELEASE_USAGE", self.check())


if __name__ == "__main__":
    unittest.main()
