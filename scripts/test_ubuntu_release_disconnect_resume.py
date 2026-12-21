"""Prove the remote async cache survives an ended controller and saved inputs replay it."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "playbooks/tasks"


class DisconnectResumeTests(unittest.TestCase):
    def test_second_controller_observes_the_same_saved_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            prefix = ["uv", "run", "ansible-playbook", "-i", "localhost,"]
            env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(tmp / "local-tmp")}
            shared = {
                "ansible_remote_tmp": str(tmp / "remote-tmp"),
                "ansible_async_dir": str(tmp / "async"),
                "jb_cleanup_report_root": str(tmp / "reports"),
                "jb_cleanup_report_local_tmp": str(tmp / "report-tmp"),
                "jb_cleanup_report_mode": "pilot-apply",
                "jb_cleanup_baseline_path": "/var/tmp/ubuntu-pilot-baseline-test/baseline.json",
            }
            apply = {
                "name": "Launch an independent local test job and save its ID",
                "hosts": "localhost",
                "connection": "local",
                "gather_facts": False,
                "vars": shared,
                "tasks": [
                    {"name": "Initialize the pilot report", "ansible.builtin.include_tasks": str(TASKS / "ubuntu-cleanup-report-init.yaml")},
                    {"name": "Start harmless background job", "ansible.builtin.command": "sleep 2", "async": 120, "poll": 0, "register": "jb_release_launch"},
                    {"name": "Record test job ID", "ansible.builtin.set_fact": {"jb_release_job_id": "{{ jb_release_launch.ansible_job_id }}"}},
                    {
                        "name": "Save the exact resume inputs",
                        "ansible.builtin.include_tasks": str(TASKS / "ubuntu-cleanup-report-write.yaml"),
                        "vars": {"jb_cleanup_report_phase": "pilot-release-launched", "jb_cleanup_report_status": "detached"},
                    },
                ],
            }
            a = tmp / "launch.yaml"
            a.write_text(yaml.safe_dump([apply]))
            launched = subprocess.run(prefix + [str(a)], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(launched.returncode, 0, launched.stdout + launched.stderr)
            inputs = tmp / "reports/localhost/latest-pilot-resume-vars.json"
            context = json.loads(inputs.read_text())
            self.assertRegex(context["jb_pilot_async_job_id"], r"^j[0-9]+\.[0-9]+$")
            self.assertEqual(context["jb_cleanup_baseline_path"], shared["jb_cleanup_baseline_path"])
            resume = {
                "name": "A different controller observes the previously launched test job",
                "hosts": "localhost",
                "connection": "local",
                "gather_facts": False,
                "vars": shared,
                "tasks": [
                    {
                        "name": "Poll the same saved remote job",
                        "ansible.builtin.async_status": {"jid": "{{ jb_pilot_async_job_id }}", "mode": "status"},
                        "register": "job",
                        "until": "job.finished | bool",
                        "retries": 10,
                        "delay": 1,
                    },
                    {"name": "Verify the original job finished successfully", "ansible.builtin.assert": {"that": ["job.finished | bool", "job.rc == 0"]}},
                ],
            }
            b = tmp / "resume.yaml"
            b.write_text(yaml.safe_dump([resume]))
            observed = subprocess.run(prefix + [str(b), "-e", f"@{inputs}"], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)


if __name__ == "__main__":
    unittest.main()
