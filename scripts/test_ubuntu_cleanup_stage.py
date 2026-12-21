"""Exercise the real GC stage condition and completion gate without touching a worker."""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
PLAY = yaml.safe_load((ROOT / "playbooks/cleanup-ubuntu-worker.yaml").read_text())[0]
TARGET = 16106127360


def nested_tasks(tasks):
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from nested_tasks(task.get(key, []))


def task_named(name):
    return copy.deepcopy(next(task for task in nested_tasks(PLAY["tasks"]) if task["name"] == name))


class CleanupStageTests(unittest.TestCase):
    def run_simulated_cleanup(self, initial_free, final_free, complete_recovery):
        decision = task_named("Record the native cleanup decision before it changes free space")
        stage = task_named("Reclaim additional headroom automatically through native kubelet garbage collection when needed")
        stage["block"] = [
            {"name": "Simulate native GC result", "ansible.builtin.set_fact": {"jb_cleanup_free_bytes": final_free}},
            {
                "name": "Simulate completed placement recovery",
                "ansible.builtin.set_fact": {"jb_cleanup_recovery_completed": True},
                "when": complete_recovery,
            },
        ]
        gate = task_named("Require release headroom after cleanup and any approved GC")
        verify = {
            "name": "Verify whether placement recovery executed",
            "ansible.builtin.assert": {
                "that": f"jb_cleanup_recovery_completed | default(false) | bool == {str(initial_free < TARGET and complete_recovery).lower()}"
            },
        }
        play = {
            "name": "Test cleanup control flow locally",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "jb_cleanup_apply": True,
                "jb_cleanup_free_bytes": initial_free,
                "jb_cleanup_min_free_bytes": TARGET,
            },
            "tasks": [decision, stage, verify, gate],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cleanup-regression.yaml"
            path.write_text(yaml.safe_dump([play]))
            env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(Path(tmp) / "ansible")}
            return subprocess.run(
                ["uv", "run", "ansible-playbook", "-i", "localhost,", str(path)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

    def test_successful_gc_keeps_recovery_tasks_enabled(self):
        result = self.run_simulated_cleanup(9583386624, 21062909952, True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reaching_headroom_without_recovery_fails(self):
        result = self.run_simulated_cleanup(9583386624, 21062909952, False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Recovery completed: False", result.stdout)

    def test_online_capacity_success_skips_native_gc(self):
        result = self.run_simulated_cleanup(21062909952, 9583386624, False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_insufficient_gc_can_complete_recovery_but_fails_headroom(self):
        result = self.run_simulated_cleanup(9583386624, 10000000000, True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Recovery completed: True", result.stdout)


    def test_report_checkpoint_writes_private_recovery_inputs_and_failure_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"
            play_path = Path(tmp) / "report-test.yaml"
            task_path = ROOT / "playbooks/tasks"
            baseline = "/var/tmp/ubuntu-cleanup-baseline-example/baseline.json"
            checksum = "a" * 64
            play = {
                "name": "Test operator report locally",
                "hosts": "localhost",
                "connection": "local",
                "gather_facts": False,
                "vars": {
                    "jb_cleanup_report_root": str(root),
                    "jb_cleanup_report_local_tmp": str(Path(tmp) / "remote"),
                    "jb_cleanup_report_mode": "apply",
                    "jb_cleanup_min_free_bytes": TARGET,
                },
                "tasks": [
                    {"name": "Initialize report", "ansible.builtin.include_tasks": str(task_path / "ubuntu-cleanup-report-init.yaml")},
                    {
                        "name": "Simulate captured original policy and baseline",
                        "ansible.builtin.set_fact": {
                            "jb_cleanup_baseline_path": baseline,
                            "jb_gc_original_stat": {"stat": {"checksum": checksum}},
                            "jb_cleanup_report_failure": {"task": "placement recovery", "message": "simulated failure"},
                            "jb_cleanup_free_bytes": 21062909952,
                        },
                    },
                    {
                        "name": "Save the failed recovery checkpoint",
                        "ansible.builtin.include_tasks": str(task_path / "ubuntu-cleanup-report-write.yaml"),
                        "vars": {"jb_cleanup_report_phase": "finished", "jb_cleanup_report_status": "failed"},
                    },
                ],
            }
            play_path.write_text(yaml.safe_dump([play]))
            result = subprocess.run(
                ["uv", "run", "ansible-playbook", "-i", "localhost,", str(play_path)],
                cwd=ROOT,
                env={**os.environ, "ANSIBLE_LOCAL_TEMP": str(Path(tmp) / "ansible")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            latest = root / "localhost" / "latest-apply.json"
            inputs = root / "localhost" / "latest-recovery-vars.json"
            report = json.loads(latest.read_text())
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["original_baseline_path"], baseline)
            self.assertEqual(report["original_kubelet_sha256"], checksum)
            self.assertEqual(report["failure"]["task"], "placement recovery")
            self.assertEqual(json.loads(inputs.read_text()), {"jb_cleanup_baseline_path": baseline, "jb_gc_expected_checksum": checksum})
            self.assertEqual(latest.stat().st_mode & 0o777, 0o600)
            self.assertEqual(inputs.stat().st_mode & 0o777, 0o600)
            self.assertEqual(latest.parent.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
