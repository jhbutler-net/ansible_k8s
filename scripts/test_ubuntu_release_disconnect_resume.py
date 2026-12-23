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
            # The production poller uses ignore_unreachable because an SSH failure
            # aborts a regular Ansible until/retries task. Inject that exact transport
            # failure once, then let the real wait_for_connection and poll recover.
            plugins = tmp / "connection_plugins"
            plugins.mkdir()
            (plugins / "unstable_local.py").write_text("""
import os
from pathlib import Path
from ansible.errors import AnsibleConnectionFailure
from ansible.plugins.connection import local

DOCUMENTATION = local.DOCUMENTATION.replace('name: local', 'name: unstable_local')

class Connection(local.Connection):
    transport = 'unstable_local'

    def exec_command(self, cmd, in_data=None, sudoable=True):
        marker = Path(os.environ['JB_TEST_DISCONNECT_MARKER'])
        if os.environ.get("JB_TEST_DISCONNECT_ALWAYS") == "1" or not marker.exists():
            marker.touch(exist_ok=True)
            raise AnsibleConnectionFailure('simulated SSH privilege escalation timeout')
        return super().exec_command(cmd, in_data=in_data, sudoable=sudoable)
""")
            env.update({"ANSIBLE_CONNECTION_PLUGINS": str(plugins), "JB_TEST_DISCONNECT_MARKER": str(tmp / "disconnected")})
            resume = {
                "name": "A different controller recovers a temporary connection failure and observes the original job",
                "hosts": "localhost",
                "connection": "unstable_local",
                "gather_facts": False,
                "vars_files": [str(ROOT / "playbooks/vars/ubuntu-release-upgrade.yaml")],
                "vars": {**shared, "jb_release_job_id": "{{ jb_pilot_async_job_id }}"},
                "tasks": [
                    {"name": "Poll the same saved remote job with the production recovery tasks",
                     "ansible.builtin.include_tasks": str(TASKS / "ubuntu-release-poll-job.yaml")},
                    {"name": "Verify the original job finished successfully after reconnecting",
                     "ansible.builtin.assert": {"that": ["jb_release_job_finished | bool", "not jb_release_detached | bool",
                                                         "jb_release_job_result.rc == 0", "jb_release_poll_disconnects == 1",
                                                         "'simulated SSH privilege escalation timeout' in jb_release_poll_last_error"]}},
                ],
            }
            b = tmp / "resume.yaml"
            b.write_text(yaml.safe_dump([resume]))
            tuning = {"ansible_become": False, "jb_release_poll_ssh_timeout": 2, "jb_release_poll_interval": 1,
                      "jb_release_poll_reconnect_timeout": 5, "jb_release_poll_total_timeout": 15}
            observed = subprocess.run(prefix + [str(b), "-e", f"@{inputs}", "-e", json.dumps(tuning)],
                                      cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(observed.returncode, 0, observed.stdout + observed.stderr)

            # A sustained outage must detach without interpreting a connection
            # error as an upgrader result, losing the saved job, or proceeding.
            resume["tasks"][-1] = {
                "name": "Verify the original job remains resumable after the outage budget expires",
                "ansible.builtin.assert": {"that": ["not jb_release_job_finished | bool", "jb_release_detached | bool",
                                                    "jb_release_poll_disconnects == 1", "jb_release_poll_stop_reason | length > 0",
                                                    "jb_release_job_id == jb_pilot_async_job_id"]},
            }
            b.write_text(yaml.safe_dump([resume]))
            env["JB_TEST_DISCONNECT_ALWAYS"] = "1"
            tuning.update({"jb_release_poll_reconnect_timeout": 2, "jb_release_poll_total_timeout": 5})
            detached = subprocess.run(prefix + [str(b), "-e", f"@{inputs}", "-e", json.dumps(tuning)],
                                      cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(detached.returncode, 0, detached.stdout + detached.stderr)


    def test_release_plays_pin_stable_remote_python_and_preserve_local_delegation(self):
        plays = ["upgrade-ubuntu-joined-worker.yaml", "upgrade-ubuntu-release.yaml", "reconcile-ubuntu-release.yaml"]
        values = [yaml.safe_load((ROOT / "playbooks" / name).read_text())[0]["vars"]["ansible_python_interpreter"]
                  for name in plays]
        self.assertEqual(len(set(values)), 1)
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            play = [{"name": "Validate the release interpreter across remote and delegated tasks", "hosts": "ubuntu-test",
                     "gather_facts": False, "vars": {"ansible_python_interpreter": values[0],
                         "ansible_remote_tmp": str(tmp / "remote-tmp")}, "tasks": [
                         {"name": "Require the stable remote interpreter", "ansible.builtin.assert":
                          {"that": "ansible_python_interpreter == '/usr/bin/python3'"}},
                         {"name": "Gather local delegated Python information", "delegate_to": "localhost",
                          "ansible.builtin.setup": {"gather_subset": ["min"]}, "register": "jb_test_local_facts"},
                         {"name": "Require the uv controller interpreter for delegated modules", "ansible.builtin.assert":
                          {"that": "jb_test_local_facts.ansible_facts.ansible_python.executable == ansible_playbook_python"}}]}]
            file = tmp / "python-path.yaml"
            file.write_text(yaml.safe_dump(play))
            env = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(tmp / "local-tmp")}
            result = subprocess.run(["uv", "run", "ansible-playbook", "-i", "ubuntu-test,", str(file)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
