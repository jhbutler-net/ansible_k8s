"""Offline coverage for the controller's strict serial stage and resume boundaries."""

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("fleet", Path(__file__).with_name("ubuntu-fleet-rollout.py"))
fleet = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fleet)


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scope = Path(__file__).resolve().parent.parent / "playbooks/vars/ubuntu-fleet-rollout.yaml"
        self.calls = []
        self.interrupt = False
        self.nodes = {}
        for node in [f"k8s-worker{i}" for i in range(1, 9)] + ["k8s-master-amd"]:
            self.nodes[node] = {"metadata": {"name": node}, "spec": {"unschedulable": False}, "status": {
                "conditions": [{"type": "Ready", "status": "True"}], "nodeInfo": {
                    "osImage": "Ubuntu 26.04.1 LTS" if node in {"k8s-worker4", "k8s-worker7"} else "Ubuntu 24.04.5 LTS",
                    "kernelVersion": "7.0.0-48-generic" if node in {"k8s-worker4", "k8s-worker7"} else "6.8.0-151-generic",
                    "kubeletVersion": "v1.36.8"}}}
        self.addCleanup(self.tmp.cleanup)

    def args(self, mode):
        return argparse.Namespace(scope=self.scope, mode=mode, approval="issue-389", control_plane_approval="issue-389",
                                  context="owner", prior_run_stopped=mode == "resume", state_root=self.root / "state",
                                  report_root=self.root / "reports")

    def command(self, argv, cwd=None):
        if argv[0] == "git":
            return "reviewed-revision"
        if argv[-1] == "json" and argv[4] == "nodes":
            return json.dumps({"items": list(self.nodes.values())})
        if argv[4] == "node":
            return json.dumps(self.nodes[argv[5]])
        self.fail(f"Unexpected controller command: {argv}")

    def child(self, argv, **kwargs):
        policy = json.loads(Path(argv[argv.index("-e") + 1].removeprefix("@")).read_text())
        node = policy["jb_maintenance_host"]
        mode = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("jb_pilot_mode="))
        self.calls.append((node, mode))
        report = {"worker": node, "fleet_run_id": policy["jb_fleet_run_id"], "approval": policy["jb_maintenance_approval"],
                  "phase": "finished", "status": "inspection-complete" if mode == "inspect" else "success",
                  "ubuntu_release": "resolute", "running_kernel": "7.0.0-48-generic", "placement_and_recovery_completed": True,
                  "pilot_package_versions": ["1.36.8-1.1"] * 3 + [policy["jb_pilot_resolute_containerd_package"]],
                  "pilot_package_holds": ["kubeadm", "kubelet", "kubectl", "containerd.io"],
                  "pilot_containerd_sha256": policy["jb_containerd_config_sha256"],
                  "pilot_gvisor_smoke": ["tinydev-gvisor-smoke-ok"],
                  "storage_canary": ["RBD provision, remount, DNS and snapshot recovery passed"], "failure": {}}
        if node == "k8s-master-amd":
            report.update({"pilot_control_plane_checkpoint": "/private/owner/backup/checkpoint.json",
                           "pilot_control_plane_backup": {"artifact_sha256": {"etcd": "a", "host": "b", "baseline": "c"}, "config": {"fingerprint": "original"}},
                           "pilot_control_plane_config": {"fingerprint": "original"}})
        else:
            report["pilot_package_versions"].append(policy["jb_worker_gvisor_package"])
            report["pilot_package_holds"].append("runsc")
        path = self.root / "reports" / node
        if self.interrupt and node == "k8s-worker2" and mode == "apply":
            self.interrupt = False
            report.update({"status": "detached", "pilot_release_async_job_id": "j123.456", "pilot_release_async_rc": None,
                           "original_baseline_path": "/var/tmp/original/baseline.json", "placement_and_recovery_completed": False,
                           "pilot_release_poll": {"stop_reason": "simulated reconnect timeout"}})
            fleet.write_json(path / "latest-pilot-resume-vars.json", {"jb_pilot_async_job_id": "j123.456", "jb_cleanup_baseline_path": "/var/tmp/original/baseline.json"})
        elif mode != "inspect":
            self.nodes[node]["status"]["nodeInfo"].update({"osImage": "Ubuntu 26.04.1 LTS", "kernelVersion": "7.0.0-48-generic"})
        fleet.write_json(path / f"latest-pilot-{mode}.json", report)
        return subprocess.CompletedProcess(argv, 0)

    def run_mode(self, mode):
        with patch.object(fleet, "command", side_effect=self.command), patch.object(fleet.subprocess, "run", side_effect=self.child):
            fleet.Rollout(self.args(mode)).run()

    def test_stages_inspect_apply_and_resume_without_advancing_on_detach(self):
        self.run_mode("inspect")
        self.assertEqual([node for node, mode in self.calls], ["k8s-worker1", "k8s-worker2", "k8s-worker3", "k8s-worker5", "k8s-worker6", "k8s-worker8", "k8s-master-amd"])
        self.calls.clear()
        self.interrupt = True
        with self.assertRaisesRegex(fleet.FleetStop, "k8s-worker2 release job j123.456 detached: simulated reconnect timeout"):
            self.run_mode("apply")
        self.assertEqual(self.calls, [("k8s-worker1", "apply"), ("k8s-worker2", "apply")])
        state = fleet.read_json(self.root / "state/latest-rollout.json")
        self.assertEqual(state["completed"], ["k8s-worker1"])
        self.assertEqual(state["current_node"], "k8s-worker2")
        self.assertEqual(state["status"], "stopped")
        self.calls.clear()
        self.run_mode("resume")
        self.assertEqual(self.calls[0], ("k8s-worker2", "resume"))
        self.assertEqual(self.calls[-1], ("k8s-master-amd", "apply"))
        self.assertNotIn(("k8s-worker1", "apply"), self.calls)
        self.assertEqual(fleet.read_json(self.root / "state/latest-rollout.json")["status"], "success")

    def test_apply_requires_matching_successful_inspection(self):
        with self.assertRaisesRegex(fleet.FleetStop, "Run the full fleet inspect"):
            self.run_mode("apply")
        self.assertEqual(self.calls, [])

    def test_scope_rejects_missing_control_plane_recovery_evidence(self):
        scope = fleet.yaml.safe_load(self.scope.read_text())
        policy = fleet.stage_policy(scope, "k8s-master-amd", "k8s-master-amd")
        with self.assertRaises(fleet.FleetStop):
            fleet.verify_success({"status": "success"}, policy, "run", "approval", True)


if __name__ == "__main__":
    unittest.main()
