#!/usr/bin/env python3
"""Run reviewed joined-node Ansible stages in sequence with persistent progress."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone

import yaml


class FleetStop(RuntimeError):
    """The next disruptive stage must wait for owner review or recovery."""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, value):
    """Atomically preserve the last known stage, including controller interruption."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.chmod(0o600)
    temporary.replace(path)


def command(argv, cwd=None):
    result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, timeout=60, check=False)
    if result.returncode != 0:
        raise FleetStop(f"{argv[0]} {argv[1]} failed: {result.stderr.strip()[:600]}")
    return result.stdout.strip()


def stage_policy(scope, node, master):
    roles = scope["jb_fleet_control_plane_policy"] if node == master else scope["jb_fleet_worker_policy"]
    return {**scope["jb_fleet_common"], **roles, **scope["jb_fleet_stage_vars"][node]}


def valid_node(node, upgraded, cordoned=False):
    info = node["status"]["nodeInfo"]
    return (
        bool(node["spec"].get("unschedulable", False)) == cordoned
        and any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
        and info["kubeletVersion"] == "v1.36.8"
        and (not upgraded or (info["osImage"] == "Ubuntu 26.04.1 LTS" and int(info["kernelVersion"].split(".")[0]) >= 7))
        and (upgraded or info["osImage"].startswith("Ubuntu 24.04"))
    )


def verify_success(report, policy, run_id, approval, master):
    expected = ["1.36.8-1.1"] * 3 + [policy["jb_pilot_resolute_containerd_package"]]
    held = {"kubeadm", "kubelet", "kubectl", "containerd.io"}
    if not master:
        expected.append(policy["jb_worker_gvisor_package"])
        held.add("runsc")
    if not (
        report.get("fleet_run_id") == run_id and report.get("approval") == approval
        and report.get("worker") == policy["jb_maintenance_host"]
        and report.get("phase") == "finished" and report.get("status") == "success"
        and report.get("placement_and_recovery_completed") is True
        and report.get("ubuntu_release") == "resolute"
        and re.match(r"^(?:[7-9]|[1-9][0-9]+)\.", report.get("running_kernel", ""))
        and report.get("pilot_package_versions") == expected
        and held.issubset(report.get("pilot_package_holds", []))
        and report.get("pilot_containerd_sha256") == policy["jb_containerd_config_sha256"]
        and any("tinydev-gvisor-smoke-ok" in line for line in report.get("pilot_gvisor_smoke", []))
        and any("RBD provision, remount, DNS and snapshot recovery passed" in line for line in report.get("storage_canary", []))
        and not report.get("failure")
    ):
        raise FleetStop(f"Incomplete or mismatched recovery evidence for {policy['jb_maintenance_host']}")
    if master and not (
        report.get("pilot_control_plane_checkpoint")
        and len(report.get("pilot_control_plane_backup", {}).get("artifact_sha256", {})) == 3
        and report.get("pilot_control_plane_config")
        and report.get("pilot_control_plane_config") == report.get("pilot_control_plane_backup", {}).get("config")
    ):
        raise FleetStop("The control-plane backup or original configuration verification is incomplete")


class Rollout:
    def __init__(self, args):
        self.args = args
        self.repo = Path(__file__).resolve().parent.parent
        self.root = args.state_root.resolve()
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.scope = yaml.safe_load(args.scope.read_text())
        self.digest = hashlib.sha256(args.scope.read_bytes()).hexdigest()
        self.order = self.scope["jb_fleet_order"]
        self.master = "k8s-master-amd"
        expected = ["k8s-worker1", "k8s-worker2", "k8s-worker3", "k8s-worker5", "k8s-worker6", "k8s-worker8", self.master]
        if self.order != expected or set(self.order) != set(self.scope["jb_fleet_stage_vars"]):
            raise FleetStop("The reviewed remaining fleet sequence differs from the approved inventory")
        self.revision = command(["git", "rev-parse", "HEAD"], cwd=self.repo)
        self.context = args.context or command(["kubectl", "config", "current-context"])
        self.latest = self.root / ("latest-inspect.json" if args.mode == "inspect" else "latest-rollout.json")
        self.reports = args.report_root.resolve()
        self.state = None

    def save(self):
        self.state["updated_utc"] = utc_now()
        write_json(self.run_dir / "rollout.json", self.state)
        write_json(self.latest, self.state)

    def new_run(self):
        run_id = uuid.uuid4().hex
        self.run_dir = self.root / run_id
        self.run_dir.mkdir(mode=0o700)
        self.state = {"run_id": run_id, "mode": self.args.mode, "scope_sha256": self.digest, "order": self.order,
                      "approval": self.args.approval, "control_plane_approval": self.args.control_plane_approval,
                      "context": self.context, "completed": [], "stages": {}, "current_node": None,
                      "status": "running", "source_revision": self.revision, "started_utc": utc_now()}
        self.save()

    def prepare(self):
        if self.args.mode == "resume":
            if not self.args.prior_run_stopped:
                raise FleetStop("Confirm the original fleet controller has exited before resuming")
            if not self.latest.exists():
                raise FleetStop("No persistent fleet rollout to resume")
            self.state = read_json(self.latest)
            if not (self.state["scope_sha256"] == self.digest and self.state["order"] == self.order
                    and self.state["approval"] == self.args.approval and self.state["context"] == self.context
                    and self.state["control_plane_approval"] == self.args.control_plane_approval):
                raise FleetStop("Resume requires the original approved fleet scope, context and approval references")
            self.run_dir = self.root / self.state["run_id"]
            if self.state["status"] == "success":
                raise FleetStop("This fleet rollout has already completed")
            completed = self.state["completed"]
            next_node = self.order[len(completed)] if len(completed) < len(self.order) else None
            if completed != self.order[:len(completed)] or self.state["current_node"] not in (None, next_node):
                raise FleetStop("Saved fleet progress does not match the reviewed serial stage order")
            self.state["status"] = "running"
            self.save()
            return
        if self.args.mode == "apply":
            if self.latest.exists():
                raise FleetStop("A fleet rollout already exists; use resume for an interrupted rollout")
            inspection_path = self.root / "latest-inspect.json"
            if not inspection_path.exists():
                raise FleetStop("Run the full fleet inspect before applying")
            inspection = read_json(inspection_path)
            if not (inspection["scope_sha256"] == self.digest and inspection["status"] == "success"
                    and inspection["completed"] == self.order and inspection["context"] == self.context):
                raise FleetStop("Review a successful inspection of the exact fleet scope and context first")
        self.new_run()

    def live_node(self, node):
        return json.loads(command(["kubectl", "--context", self.context, "get", "node", node, "-o", "json"]))

    def report(self, node, mode):
        path = self.reports / node / f"latest-pilot-{mode}.json"
        if not path.exists():
            return None, path
        result = read_json(path)
        if result.get("fleet_run_id") != self.state["run_id"]:
            return None, path
        return result, path

    def finish_stage(self, node, report, path, policy):
        if self.args.mode == "inspect":
            if report.get("worker") != node or report.get("status") != "inspection-complete" or report.get("phase") != "finished":
                raise FleetStop(f"Inspection incomplete for {node}; see {path}")
        else:
            verify_success(report, policy, self.state["run_id"], self.args.approval, node == self.master)
            if not valid_node(self.live_node(node), upgraded=True):
                raise FleetStop(f"Live node recovery not verified for {node}")
        self.state["completed"].append(node)
        self.state["stages"][node].update({"status": "success", "report": str(path), "finished_utc": utc_now()})
        self.state["current_node"] = None
        self.save()
        print(f"{node}: complete; evidence {path}", flush=True)

    def recovery_mode(self, node, policy):
        """Adopt a completed recovery, resume the original job, or stop on an unsafe phase."""
        prior, prior_path = self.report(node, "resume")
        apply, apply_path = self.report(node, "apply")
        for report, path in [(prior, prior_path), (apply, apply_path)]:
            if report and report.get("status") == "success":
                self.finish_stage(node, report, path, policy)
                return None
        original, original_path = max(((item, path) for item, path in ((prior, prior_path), (apply, apply_path)) if item),
                                      key=lambda candidate: candidate[0].get("updated_utc", ""), default=(None, None))
        if original and original.get("pilot_release_async_job_id"):
            if original.get("pilot_release_async_rc") not in (None, 0):
                raise FleetStop(f"Original release job on {node} failed; perform its explicitly reviewed recovery first. See {original_path}")
            resume_path = self.reports / node / "latest-pilot-resume-vars.json"
            inputs = read_json(resume_path)
            if not (inputs.get("jb_pilot_async_job_id") == original["pilot_release_async_job_id"]
                    and inputs.get("jb_cleanup_baseline_path") == original.get("original_baseline_path")):
                raise FleetStop(f"Resume inputs differ from the original job and baseline for {node}")
            return "resume"
        live = self.live_node(node)
        if original and (
            original.get("pilot_prelaunch_recoverable") is True
            or ("pilot_prelaunch_recoverable" not in original and original.get("phase") == "pilot-drained"
                and original.get("status") == "running")
        ):
            if not (original.get("worker") == node and original.get("approval") == self.args.approval
                    and original.get("ubuntu_release") == "noble" and original.get("original_baseline_path")
                    and valid_node(live, upgraded=False, cordoned=True)):
                raise FleetStop(f"Prelaunch recovery checkpoint or live cordoned Noble state differs for {node}")
            inputs = read_json(self.reports / node / "latest-pilot-resume-vars.json")
            if (inputs.get("jb_pilot_async_job_id")
                    or inputs.get("jb_cleanup_baseline_path") != original["original_baseline_path"]):
                raise FleetStop(f"Prelaunch recovery inputs differ from the original baseline for {node}")
            policy.update({"jb_pilot_resume_prelaunch": True, "jb_pilot_prelaunch_report_path": str(original_path)})
            return "resume"
        if valid_node(live, upgraded=False):
            return "apply"
        raise FleetStop(f"{node} was interrupted before a recoverable release job was recorded; inspect its saved checkpoint and recover the cordon before restarting")

    def execute_stage(self, node, lock_fd):
        policy = stage_policy(self.scope, node, self.master)
        mode = "inspect" if self.args.mode == "inspect" else "apply"
        if self.args.mode == "resume" and self.state["current_node"] == node:
            mode = self.recovery_mode(node, policy)
            if mode is None:
                return
        self.state["current_node"] = node
        stage = self.state["stages"].setdefault(node, {"attempts": []})
        ordinal = len(stage["attempts"]) + 1
        log = self.run_dir / f"{node}-{ordinal}-{mode}.log"
        stage["attempts"].append({"mode": mode, "log": str(log), "source_revision": self.revision, "started_utc": utc_now()})
        stage["status"] = "running"
        self.save()
        inputs = self.run_dir / f"{node}-vars.json"
        policy.update({"jb_maintenance_approval": self.args.approval, "jb_control_plane_approval": self.args.control_plane_approval,
                       "jb_cleanup_controller_context": self.context, "jb_fleet_run_id": self.state["run_id"],
                       "jb_cleanup_report_root": str(self.reports)})
        write_json(inputs, policy)
        stage["inputs"] = str(inputs)
        self.save()
        argv = ["uv", "run", "ansible-playbook", "-i", str(self.repo / "cluster.yaml"),
                str(self.repo / "playbooks/upgrade-ubuntu-joined-worker.yaml"), "--limit", node,
                "-e", f"@{inputs}", "-e", f"jb_pilot_mode={mode}"]
        if mode == "resume":
            argv += ["-e", "jb_pilot_prior_run_stopped=true", "-e", f"@{self.reports / node / 'latest-pilot-resume-vars.json'}"]
        print(f"{node}: {mode}; log {log}", flush=True)
        with log.open("w") as stream:
            log.chmod(0o600)
            # The inherited lock prevents a second fleet runner while this child is still active.
            result = subprocess.run(argv, cwd=self.repo, stdout=stream, stderr=subprocess.STDOUT,
                                    pass_fds=(lock_fd,), check=False)
        report, path = self.report(node, mode)
        stage["attempts"][-1]["rc"] = result.returncode
        if report:
            stage["report"] = str(path)
            stage["report_status"] = report.get("status")
        self.save()
        if result.returncode != 0 or not report:
            raise FleetStop(f"{node} stage failed; see {log} and {path}")
        if report.get("status") == "detached":
            reason = report.get("pilot_release_poll", {}).get("stop_reason") or "No terminal release result was observed"
            job = report.get("pilot_release_async_job_id", "unknown")
            raise FleetStop(f"{node} release job {job} detached: {reason}. Resume using the saved job; see {path}")
        self.finish_stage(node, report, path, policy)

    def verify_entire_fleet(self):
        nodes = json.loads(command(["kubectl", "--context", self.context, "get", "nodes", "-o", "json"]))["items"]
        expected = set(self.order) | {"k8s-worker4", "k8s-worker7"}
        if {node["metadata"]["name"] for node in nodes} != expected:
            raise FleetStop("The live node inventory differs from the accepted fleet")
        if not all(valid_node(node, upgraded=True) for node in nodes):
            raise FleetStop("At least one fleet node is not Ready, schedulable and aligned to 26.04.1/Linux 7/Kubernetes 1.36.8")
        self.state["final_node_verification"] = {node["metadata"]["name"]: node["status"]["nodeInfo"] for node in nodes}

    def run(self):
        with (self.root / "rollout.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise FleetStop("Another fleet controller is active; wait for it to stop") from error
            self.prepare()
            try:
                for node in self.order:
                    if node not in self.state["completed"]:
                        self.execute_stage(node, lock.fileno())
                if self.args.mode != "inspect":
                    self.verify_entire_fleet()
                self.state["status"] = "success"
                self.save()
                print(f"Fleet {self.args.mode} complete. Evidence: {self.latest}", flush=True)
            except (FleetStop, OSError, ValueError, KeyError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                self.state["status"] = "stopped"
                self.state["failure"] = str(error) or type(error).__name__
                current = self.state["current_node"]
                if current and current in self.state["stages"]:
                    self.state["stages"][current]["status"] = "stopped"
                self.save()
                raise FleetStop(f"Fleet stopped at {self.state['current_node']}: {self.state['failure']}. Report: {self.latest}") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--mode", choices=["inspect", "apply", "resume"], default="inspect")
    parser.add_argument("--approval", default="")
    parser.add_argument("--control-plane-approval", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--prior-run-stopped", action="store_true")
    parser.add_argument("--state-root", type=Path, default=Path.home() / ".local/state/ansible-k8s/ubuntu-fleet/rollout")
    parser.add_argument("--report-root", type=Path, default=Path.home() / ".local/state/ansible-k8s/ubuntu-cleanup")
    args = parser.parse_args()
    if args.mode != "inspect" and not (args.approval and args.control_plane_approval):
        parser.error("Apply and resume require owner-approved fleet and control-plane outage references")
    os.umask(0o077)
    try:
        Rollout(args).run()
    except (FleetStop, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
