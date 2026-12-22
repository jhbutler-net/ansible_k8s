"""Offline coverage for the controller's strict serial stage and resume boundaries."""

import argparse
import pwd
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location("fleet", Path(__file__).with_name("ubuntu-fleet-rollout.py"))
fleet = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fleet)


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.scope = Path(__file__).resolve().parent.parent / "playbooks/vars/ubuntu-fleet-rollout.yaml"
        self.calls = []
        self.credential = Mock()
        self.credential.directory = self.root / "credential"
        self.credential.summary.return_value = None
        self.credential.retained_message.return_value = ""
        self.interrupt = False
        self.interrupt_prelaunch = False
        self.prelaunch_resume_seen = False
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
                                  context="owner", prior_run_stopped=mode in {"resume", "cleanup-credential"}, state_root=self.root / "state",
                                  report_root=self.root / "reports", credential_hours=24)

    def command(self, argv, cwd=None):
        if argv[0] == "git":
            return "reviewed-revision"
        if argv[:1] == ["kubectl"] and "auth" in argv:
            return "yes"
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
        if self.interrupt_prelaunch and node == "k8s-worker2" and mode == "apply":
            self.interrupt_prelaunch = False
            self.nodes[node]["spec"]["unschedulable"] = True
            report.update({"status": "running", "phase": "pilot-drained", "ubuntu_release": "noble",
                           "original_baseline_path": "/var/tmp/ubuntu-pilot-baseline-original/baseline.json",
                           "pilot_release_async_job_id": "", "placement_and_recovery_completed": False})
            fleet.write_json(path / "latest-pilot-resume-vars.json", {"jb_cleanup_baseline_path": report["original_baseline_path"]})
            fleet.write_json(path / "latest-pilot-apply.json", report)
            return subprocess.CompletedProcess(argv, 4)
        if mode == "resume" and policy.get("jb_pilot_resume_prelaunch"):
            self.prelaunch_resume_seen = True
            self.assertEqual(node, "k8s-worker2")
            self.assertEqual(policy["jb_pilot_prelaunch_report_path"], str(path / "latest-pilot-apply.json"))
            self.assertIn(f"@{path / 'latest-pilot-resume-vars.json'}", argv)
            self.assertTrue(self.nodes[node]["spec"]["unschedulable"])
            self.nodes[node]["spec"]["unschedulable"] = False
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
        with patch.object(fleet, "command", side_effect=self.command), patch.object(fleet.subprocess, "run", side_effect=self.child), \
                patch.object(fleet, "MaintenanceCredential", return_value=self.credential):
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
        self.credential.cleanup.assert_not_called()
        self.assertEqual(state["current_node"], "k8s-worker2")
        self.assertEqual(state["status"], "stopped")
        self.calls.clear()
        self.run_mode("resume")
        self.assertEqual(self.calls[0], ("k8s-worker2", "resume"))
        self.assertEqual(self.calls[-1], ("k8s-master-amd", "apply"))
        self.assertNotIn(("k8s-worker1", "apply"), self.calls)
        self.assertEqual(fleet.read_json(self.root / "state/latest-rollout.json")["status"], "success")
        self.credential.cleanup.assert_called_once()
        self.assertIn("k8s-master-amd", self.credential.prepare.call_args.args[0])

    def test_resume_an_interrupted_drained_noble_stage_without_starting_again(self):
        self.run_mode("inspect")
        self.calls.clear()
        self.interrupt_prelaunch = True
        with self.assertRaisesRegex(fleet.FleetStop, "k8s-worker2 stage failed"):
            self.run_mode("apply")
        report = self.root / "reports/k8s-worker2/latest-pilot-apply.json"
        prior = fleet.read_json(report)
        # A prepared checkpoint could have lost the job-launch receipt. Refuse it.
        fleet.write_json(report, {**prior, "phase": "pilot-noble-prepared"})
        with self.assertRaisesRegex(fleet.FleetStop, "before a recoverable release job was recorded"):
            self.run_mode("resume")
        # Restore the exact older drained checkpoint, but reject mismatched inputs.
        fleet.write_json(report, prior)
        inputs = report.parent / "latest-pilot-resume-vars.json"
        fleet.write_json(inputs, {"jb_cleanup_baseline_path": "/var/tmp/other/baseline.json"})
        with self.assertRaisesRegex(fleet.FleetStop, "Prelaunch recovery inputs differ"):
            self.run_mode("resume")
        fleet.write_json(inputs, {"jb_cleanup_baseline_path": prior["original_baseline_path"]})
        self.calls.clear()
        self.run_mode("resume")
        self.assertTrue(self.prelaunch_resume_seen)
        self.assertEqual(self.calls[0], ("k8s-worker2", "resume"))
        self.assertNotIn(("k8s-worker1", "apply"), self.calls)

    def test_ansible_prelaunch_checkpoint_validation(self):
        report = self.root / "reports/localhost/latest-pilot-apply.json"
        baseline = "/var/tmp/ubuntu-pilot-baseline-original/baseline.json"
        evidence = {"worker": "localhost", "fleet_run_id": "original-run", "approval": "issue-389",
                    "ubuntu_release": "noble", "original_baseline_path": baseline, "original_baseline_host": "master",
                    "pilot_release_async_job_id": "", "phase": "pilot-drained", "status": "running"}
        fleet.write_json(report, evidence)
        tasks = Path(__file__).resolve().parents[1] / "playbooks/tasks"
        play = [{"name": "Verify saved prelaunch evidence", "hosts": "localhost", "connection": "local",
                 "gather_facts": False, "vars": {"jb_pilot_prelaunch_report_path": str(report),
                     "jb_cleanup_report_root": str(self.root / "reports"), "jb_cleanup_baseline_path": baseline,
                     "jb_fleet_run_id": "original-run", "jb_maintenance_approval": "issue-389", "jb_drain_host": "master"},
                 "tasks": [{"name": "Run production checkpoint validation",
                            "ansible.builtin.include_tasks": str(tasks / "ubuntu-pilot-prelaunch-evidence.yaml")},
                           {"name": "Require prelaunch eligibility", "ansible.builtin.assert":
                            {"that": "jb_pilot_prelaunch_recoverable | bool"}}]}]
        file = self.root / "verify-checkpoint.yaml"
        file.write_text(yaml.safe_dump(play))
        argv = ["uv", "run", "ansible-playbook", "-i", "localhost,", str(file)]
        env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(self.root / "local-tmp")}
        result = subprocess.run(argv, cwd=tasks.parent.parent, env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fleet.write_json(report, {**evidence, "phase": "pilot-noble-prepared"})
        result = subprocess.run(argv, cwd=tasks.parent.parent, env=env, text=True, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("original drained and prelaunch checkpoint is required", result.stdout)

    def test_manual_credential_cleanup_preserves_stopped_rollout(self):
        self.run_mode("inspect")
        self.interrupt = True
        with self.assertRaises(fleet.FleetStop):
            self.run_mode("apply")
        self.calls.clear()
        self.run_mode("cleanup-credential")
        self.credential.cleanup.assert_called_once()
        self.assertEqual(self.calls, [])
        state = fleet.read_json(self.root / "state/latest-rollout.json")
        self.assertEqual(state["status"], "stopped")
        self.assertEqual(state["completed"], ["k8s-worker1"])

    def test_apply_requires_matching_successful_inspection(self):
        with self.assertRaisesRegex(fleet.FleetStop, "Run the full fleet inspect"):
            self.run_mode("apply")
        self.assertEqual(self.calls, [])

    def test_scope_rejects_missing_control_plane_recovery_evidence(self):
        scope = fleet.yaml.safe_load(self.scope.read_text())
        policy = fleet.stage_policy(scope, "k8s-master-amd", "k8s-master-amd")
        with self.assertRaises(fleet.FleetStop):
            fleet.verify_success({"status": "success"}, policy, "run", "approval", True)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.run_id = "a" * 32
        self.nodes = ["k8s-worker2", "k8s-master-amd"]
        self.remote = set()
        self.lose_install_receipt = True
        self.block_removal = False
        self.repo = Path(__file__).resolve().parents[1]

    def credential(self):
        return fleet.MaintenanceCredential(self.repo, self.root, self.run_id, "issue-389", 24, 0)

    def inventory(self, nodes):
        return {node: {"address": f"192.168.88.{202 + index}", "user": "jbutler", "port": 22,
                       "user_known_hosts": "~/.ssh/known_hosts", "global_known_hosts": "/etc/ssh/ssh_known_hosts",
                       "status": "planned"} for index, node in enumerate(nodes)}

    def play(self, node, mode, temporary):
        if mode == "install":
            self.assertFalse(temporary)
            self.remote.add(node)
            if node == self.nodes[-1] and self.lose_install_receipt:
                self.lose_install_receipt = False
                raise fleet.FleetStop("simulated lost install response")
        elif mode == "verify":
            self.assertTrue(temporary)
            if node not in self.remote:
                raise fleet.FleetStop("simulated missing key")
        elif mode == "remove":
            if node == self.nodes[-1] and self.block_removal:
                raise fleet.FleetStop("simulated unreachable host")
            self.remote.discard(node)
        else:
            self.fail(f"Unexpected credential operation {mode}")

    def test_partial_install_resume_and_partial_revocation(self):
        credential = self.credential()
        with patch.object(credential, "inventory", side_effect=self.inventory), patch.object(credential, "play", side_effect=self.play):
            with self.assertRaisesRegex(fleet.FleetStop, "lost install response"):
                credential.prepare(self.nodes)
        self.assertEqual(credential.pending(), self.nodes)
        mode = credential.private_key.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        fingerprint = credential.record["fingerprint"]
        config = subprocess.run(["ssh", "-G", "-F", str(credential.config), "192.168.88.202"],
                                capture_output=True, text=True, check=True).stdout
        self.assertIn("identityagent none", config)
        self.assertIn("identitiesonly yes", config)
        self.assertIn("stricthostkeychecking true", config)
        self.assertEqual([line for line in config.splitlines() if line.startswith("identityfile ")],
                         [f"identityfile {credential.private_key}"])
        # Reopen the manifest as a different controller and adopt the already-installed key.
        credential = self.credential()
        with patch.object(credential, "play", side_effect=self.play) as play:
            credential.prepare(self.nodes)
            self.assertEqual(credential.record["fingerprint"], fingerprint)
            self.assertEqual([call.args[1] for call in play.call_args_list], ["verify", "verify"])
            self.block_removal = True
            with self.assertRaisesRegex(fleet.FleetStop, "revocation incomplete on k8s-master-amd"):
                credential.cleanup()
            self.assertEqual(credential.pending(), ["k8s-master-amd"])
            self.assertTrue(credential.private_key.exists())
            self.assertIn("k8s-master-amd", credential.retained_message())
        # Retry revocation without a new release or another key; no local private key remains.
        credential = self.credential()
        self.block_removal = False
        with patch.object(credential, "play", side_effect=self.play):
            credential.cleanup()
        self.assertEqual(credential.record["status"], "revoked")
        self.assertFalse(credential.private_key.exists())
        self.assertEqual(self.remote, set())
        self.assertEqual(credential.pending(), [])

    def test_authorized_key_module_preserves_original_owner_key_and_expiry(self):
        credential = self.credential()
        with patch.object(credential, "inventory", side_effect=self.inventory):
            credential.mint(self.nodes)
        original = self.root / "original"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(original)], check=True)
        authorized = self.root / "authorized_keys"
        authorized.write_text(original.with_suffix(".pub").read_text())
        authorized.chmod(0o600)
        original_line = authorized.read_text()
        args = {"user": pwd.getpwuid(os.getuid()).pw_name, "path": str(authorized), "key": credential.record["public_key"],
                "key_options": f'restrict,pty,expiry-time="{credential.record["expires_ssh"]}"',
                "exclusive": False, "manage_dir": False, "state": "present"}
        tasks = [{"name": "Install temporary key in isolated fixture", "ansible.posix.authorized_key": args},
                 {"name": "Verify exact key options idempotently", "ansible.posix.authorized_key": args,
                  "check_mode": True, "register": "result"},
                 {"name": "Require unchanged key options", "ansible.builtin.assert": {"that": "not result.changed"}}]
        play = [{"name": "Check temporary authorized key handling in a local fixture", "hosts": "localhost",
                 "connection": "local", "gather_facts": False, "vars": {"ansible_remote_tmp": str(self.root / "remote-tmp")}, "tasks": tasks}]
        file = self.root / "authorized-keys-test.yaml"
        file.write_text(yaml.safe_dump(play))
        env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(self.root / "local-tmp")}
        argv = ["uv", "run", "ansible-playbook", "-i", "localhost,", str(file)]
        result = subprocess.run(argv, cwd=self.repo, env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(original_line.strip(), authorized.read_text())
        self.assertIn(f'expiry-time="{credential.record["expires_ssh"]}"', authorized.read_text())
        self.assertIn(credential.record["public_key"], authorized.read_text())
        remove = {**args, "state": "absent"}
        remove.pop("key_options")
        play[0]["tasks"] = [{"name": "Remove only generated identity", "ansible.posix.authorized_key": remove}]
        file.write_text(yaml.safe_dump(play))
        result = subprocess.run(argv, cwd=self.repo, env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(authorized.read_text(), original_line)
        credential.cleanup()

    def test_expired_credential_is_revoked_using_owner_access_before_reissue(self):
        self.lose_install_receipt = False
        credential = self.credential()
        with patch.object(credential, "inventory", side_effect=self.inventory), patch.object(credential, "play", side_effect=self.play):
            credential.prepare(self.nodes)
        old_key = credential.private_key
        credential.record["expires_utc"] = "2000-01-01T00:00:00+00:00"
        credential.save()
        credential = self.credential()
        with patch.object(credential, "inventory", side_effect=self.inventory), patch.object(credential, "play", side_effect=self.play) as play:
            credential.prepare(self.nodes)
            self.assertTrue(all(not call.kwargs["temporary"] for call in play.call_args_list if call.args[1] == "remove"))
            credential.cleanup()
        self.assertFalse(old_key.exists())
        self.assertFalse(credential.private_key.exists())
        self.assertEqual(self.remote, set())


if __name__ == "__main__":
    unittest.main()
