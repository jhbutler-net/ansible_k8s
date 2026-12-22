"""Regression tests for the exact-source reconciliation plan used by joined pilots."""

import importlib.util
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("ubuntu-joined-source-plan.py")
SPEC = importlib.util.spec_from_file_location("joined_source_plan", SCRIPT)
PLAN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PLAN)


class JoinedSourcePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sources = self.root / "etc/apt/sources.list.d"
        self.sources.mkdir(parents=True)
        self.arch = "arm64"
        self.date = "20261102"
        self.specs = PLAN.source_specs(self.arch, self.date)

    def tearDown(self):
        self.tmp.cleanup()

    def write_legacy(self, disabled=False):
        for name, suite in [("docker", "noble"), ("kubernetes", "/"), ("gvisor", "release")]:
            spec = self.specs[name]
            path = next(path for path in spec["paths"] if path.endswith(".list"))
            options = (f"arch={spec['arch']} " if spec["arch"] else "") + f"signed-by={spec['key']}"
            line = f"deb [{options}] {spec['uri']} {suite} {spec['components']}".rstrip()
            if disabled:
                line = f"# {line} # disabled on upgrade to resolute"
            (self.sources / path).write_text(line + "\n")

    def test_reviewed_legacy_sources_plan_three_backups_and_pinned_targets(self):
        self.write_legacy()
        result = PLAN.plan(self.root, self.arch, self.date)
        self.assertEqual(len(result["previous_sources"]), 3)
        self.assertTrue(all(len(item["sha256"]) == 64 for item in result["previous_sources"]))
        gvisor = next(item for item in result["desired_sources"] if item["path"].endswith("gvisor.sources"))
        self.assertIn("Suites: 20261102", gvisor["content"])
        self.assertIn("Signed-By: /etc/apt/keyrings/gvisor.asc", gvisor["content"])

    def test_release_upgrader_disabled_lists_are_recognized(self):
        self.write_legacy(disabled=True)
        self.assertEqual(len(PLAN.plan(self.root, self.arch, self.date)["previous_sources"]), 3)

    def test_canonical_sources_are_idempotent(self):
        for spec in self.specs.values():
            (self.sources / spec["canonical"]).write_text(PLAN.canonical(spec))
        self.assertEqual(PLAN.plan(self.root, self.arch, self.date)["previous_sources"], [])

    def test_disabled_known_deb822_is_backed_up(self):
        spec = self.specs["docker"]
        (self.sources / spec["canonical"]).write_text(PLAN.canonical(spec).replace("Suites: resolute", "Suites: noble") + "Enabled: no\n")
        self.assertEqual(len(PLAN.plan(self.root, self.arch, self.date)["previous_sources"]), 1)

    def test_control_plane_keeps_only_docker_and_kubernetes_sources(self):
        for name in ("docker", "kubernetes"):
            spec = PLAN.source_specs("amd64", self.date)[name]
            (self.sources / spec["canonical"]).write_text(PLAN.canonical(spec))
        plan = PLAN.plan(self.root, "amd64", None)
        self.assertEqual(len(plan["desired_sources"]), 2)
        self.assertEqual(plan["previous_sources"], [])
        (self.sources / "gvisor.sources").write_text(PLAN.canonical(self.specs["gvisor"]))
        with self.assertRaisesRegex(ValueError, "Unexpected gVisor"):
            PLAN.plan(self.root, "amd64", None)

    def test_competing_source_is_refused(self):
        (self.sources / "custom.sources").write_text(PLAN.canonical(self.specs["docker"]))
        with self.assertRaisesRegex(ValueError, "competing"):
            PLAN.plan(self.root, self.arch, self.date)

    def test_mixed_legacy_contents_are_refused(self):
        self.write_legacy()
        (self.sources / "gvisor.list").write_text((self.sources / "gvisor.list").read_text() + "deb https://example.invalid/ release main\n")
        with self.assertRaisesRegex(ValueError, "Unexpected source content"):
            PLAN.plan(self.root, self.arch, self.date)


if __name__ == "__main__":
    unittest.main()
