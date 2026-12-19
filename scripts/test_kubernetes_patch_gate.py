"""Offline checks of maintenance guards that must never silently permit an unsafe drain."""

import importlib.util
import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
import yaml
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "patch_gate", Path(__file__).with_name("kubernetes-patch-gate.py")
)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def cluster(enable_pdb=False, reuse=True):
    return {
        "metadata": {"namespace": "postgres", "name": "db"},
        "spec": {
            "instances": 1,
            "enablePDB": enable_pdb,
            "nodeMaintenanceWindow": {"reusePVC": reuse},
        },
    }


def pod():
    return {
        "metadata": {
            "namespace": "postgres",
            "name": "db-1",
            "labels": {"cnpg.io/cluster": "db", "cnpg.io/instanceRole": "primary"},
            "ownerReferences": [{"kind": "Cluster", "name": "db", "controller": True}],
        },
        "spec": {
            "nodeName": "worker1",
            "volumes": [{"name": "scratch", "emptyDir": {}}],
        },
        "status": {"phase": "Running"},
    }


def pdb():
    return {
        "metadata": {"namespace": "postgres", "name": "db-primary"},
        "spec": {
            "selector": {
                "matchLabels": {
                    "cnpg.io/cluster": "db",
                    "cnpg.io/instanceRole": "primary",
                }
            }
        },
        "status": {"disruptionsAllowed": 0},
    }


class PatchGateTests(unittest.TestCase):
    def test_category_lists_match_ansible_and_default_enabled(self):
        variables = yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "playbooks/vars/k8s-patch.yaml").read_text()
        )
        self.assertEqual(variables["jb_k8s_disabled_checks"], [])
        self.assertEqual(tuple(variables["jb_k8s_cluster_categories"]), gate.phase_checks("before"))
        self.assertEqual(tuple(variables["jb_k8s_drain_categories"]), gate.phase_checks("drain"))
        self.assertEqual(set(variables["jb_k8s_placement_categories"]), gate.PLACEMENT_CHECKS)
        self.assertTrue(set(gate.CLUSTER_CHECKS) <= set(variables["jb_k8s_check_categories"]))

    def test_category_skip_avoids_check_and_reports_status(self):
        output = io.StringIO()
        with patch.dict(gate.CLUSTER_CHECKS, {"ceph-health": unittest.mock.Mock()}) as checks:
            with redirect_stdout(output):
                gate.cluster_health(
                    {"disabled_checks": ["ceph-health"]}, "after", "worker1",
                    category="ceph-health",
                )
                checks["ceph-health"].assert_not_called()
                gate.cluster_health({}, "after", "worker1", category="ceph-health")
                checks["ceph-health"].assert_called_once_with({}, "after", "worker1", None)
        self.assertIn("[SKIP] after/ceph-health", output.getvalue())
        self.assertIn("[PASS] after/ceph-health", output.getvalue())

    def test_category_failure_still_stops_stage(self):
        with patch.dict(gate.CLUSTER_CHECKS, {
            "api": unittest.mock.Mock(side_effect=gate.GateError("unready")),
            "etcd": unittest.mock.Mock(),
        }) as checks:
            with self.assertRaisesRegex(gate.GateError, "unready"):
                gate.cluster_health({}, "before", "worker1")
            checks["etcd"].assert_not_called()

    def test_etcd_image_uses_ready_cached_digest(self):
        image = "registry.k8s.io/etcd@sha256:" + "a" * 64
        pods = {"items": [{"status": {"containerStatuses": [
            {"name": "etcd", "ready": True, "imageID": image}
        ]}}]}
        with patch.object(gate, "kube", return_value=json.dumps(pods)):
            with patch.object(gate, "run", return_value=image):
                self.assertEqual(gate.etcd_image(), image)
            with patch.object(gate, "run", return_value="registry.k8s.io/etcd:3.6.8-0"):
                with self.assertRaisesRegex(gate.GateError, "not cached"):
                    gate.etcd_image()

    def test_etcd_health_checks_advertised_endpoint_used_by_kubeadm(self):
        endpoint = "https://192.168.88.200:2379"
        pod = {"metadata": {"annotations": {"kubeadm.kubernetes.io/etcd.advertise-client-urls": endpoint}},
               "status": {"hostIP": "192.168.88.200"}}
        responses = [json.dumps([{"Status": {"version": "3.6.8"}}]),
                     json.dumps({"members": [{"clientURLs": [endpoint], "peerURLs": ["https://192.168.88.200:2380"]}]}),
                     "healthy", "healthy", "", "etcdctl version: 3.6.8", "etcdutl version: 3.6.8"]
        with patch.object(gate, "etcd_pod", return_value=pod), patch.object(gate, "etcd_image", return_value="image"), patch.object(gate, "etcd_tool", side_effect=responses) as tool:
            self.assertEqual(gate.etcd_health(), "image")
            for call in tool.call_args_list[:3]:
                self.assertEqual(call.kwargs["endpoint"], endpoint)
            self.assertNotIn("endpoint", tool.call_args_list[3].kwargs)
        stale_member = json.dumps({"members": [{"clientURLs": [endpoint], "peerURLs": ["https://192.168.88.209:2380"]}]})
        with patch.object(gate, "etcd_pod", return_value=pod), patch.object(gate, "etcd_image", return_value="image"), patch.object(gate, "etcd_tool", side_effect=[responses[0], stale_member]):
            with self.assertRaisesRegex(gate.GateError, "registered peer URLs"):
                gate.etcd_health()
        pod["metadata"]["annotations"]["kubeadm.kubernetes.io/etcd.advertise-client-urls"] = "https://192.168.88.209:2379"
        with patch.object(gate, "etcd_pod", return_value=pod), patch.object(gate, "etcd_image", return_value="image"):
            with self.assertRaisesRegex(gate.GateError, "does not match its host IP"):
                gate.etcd_health()

    def test_online_and_offline_etcd_tools_have_separate_mounts(self):
        image = "registry.k8s.io/etcd@sha256:" + "a" * 64
        with patch.object(gate, "run", return_value="ok") as run:
            gate.etcd_tool(image, "etcdctl", "snapshot", "save", "/backup/etcd.db",
                           online=True, directory=Path("/var/backups/patch"), timeout=900)
            online = run.call_args.args[0]
            self.assertIn("--net-host", online)
            self.assertIn("--rm", online)
            self.assertIn(image, online)
            self.assertIn("etcdctl", online)
            self.assertIn("/backup/etcd.db", online)
            mounts = [online[i + 1] for i, arg in enumerate(online) if arg == "--mount"]
            self.assertEqual(len(mounts), 4)
            self.assertTrue(all(mount.endswith(":ro") for mount in mounts[:3]))
            self.assertEqual(mounts[-1], "type=bind,src=/var/backups/patch,dst=/backup,options=rbind:rw")
            gate.etcd_tool(image, "etcdutl", "snapshot", "restore", "/backup/etcd.db",
                           "--data-dir", "/backup/restore/data", directory=Path("/var/backups/patch"))
            offline = run.call_args.args[0]
            self.assertNotIn("--net-host", offline)
            self.assertNotIn("--env", offline)
            self.assertEqual(offline.count("--mount"), 1)
            self.assertIn("etcdutl", offline)
            self.assertTrue(all("/var/lib/etcd" not in arg for arg in online + offline))

    def test_singleton_requires_disabled_operator_pdb_and_preserved_pvc(self):
        config = {"singleton_databases": ["postgres/db"]}
        with patch.object(gate, "items", return_value=[]):
            gate.check_singletons(config, [cluster()])
            with self.assertRaisesRegex(gate.GateError, "enablePDB=false"):
                gate.check_singletons(config, [cluster(enable_pdb=True)])
            with self.assertRaisesRegex(gate.GateError, "Unsafe PVC reuse"):
                gate.check_singletons(config, [cluster(reuse=False)])
        with patch.object(gate, "items", return_value=[pdb()]):
            with self.assertRaisesRegex(gate.GateError, "has not removed"):
                gate.check_singletons(config, [cluster()])

    def test_accepted_downtime_cannot_bypass_pdb(self):
        config = {
            "accepted_downtime": ["postgres/Cluster/db"],
            "accepted_emptydir": ["postgres/Cluster/db"],
        }
        with patch.object(
            gate,
            "items",
            side_effect=lambda name: [pdb()] if name == "poddisruptionbudgets" else [],
        ):
            with self.assertRaisesRegex(gate.GateError, "PDB blocks"):
                gate.check_eviction_policy(
                    config, {"worker1"}, [pod()], [], [], [cluster()]
                )
        with patch.object(gate, "items", return_value=[]):
            gate.check_eviction_policy(
                config, {"worker1"}, [pod()], [], [], [cluster()]
            )
            with self.assertRaisesRegex(gate.GateError, "Accept downtime"):
                gate.check_eviction_policy(
                    {**config, "accepted_downtime": []},
                    {"worker1"},
                    [pod()],
                    [],
                    [],
                    [cluster()],
                )
            with self.assertRaisesRegex(gate.GateError, "emptyDir"):
                gate.check_eviction_policy(
                    {**config, "accepted_emptydir": []},
                    {"worker1"},
                    [pod()],
                    [],
                    [],
                    [cluster()],
                )

    def test_pdb_match_expressions(self):
        labels = {"role": "primary"}
        self.assertTrue(
            gate.matches_selector(
                labels,
                {
                    "matchExpressions": [
                        {"key": "role", "operator": "In", "values": ["primary"]}
                    ]
                },
            )
        )
        self.assertFalse(
            gate.matches_selector(
                labels,
                {
                    "matchExpressions": [
                        {"key": "role", "operator": "NotIn", "values": ["primary"]}
                    ]
                },
            )
        )
        self.assertTrue(
            gate.matches_selector(
                labels,
                {"matchExpressions": [{"key": "other", "operator": "DoesNotExist"}]},
            )
        )
        self.assertTrue(gate.matches_selector(labels, {}))

    def test_capture_completed_preflight_baseline(self):
        node = {
            "metadata": {"name": "worker1"},
            "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        pvc = {
            "metadata": {"namespace": "postgres", "name": "db-1", "uid": "original"},
            "spec": {"volumeName": "pv-1"},
            "status": {"phase": "Bound"},
        }
        resource = {"metadata": {"namespace": "postgres", "name": "db"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            def resources(name):
                if name == "nodes":
                    return [node]
                if name == "persistentvolumeclaims":
                    return [pvc]
                return [resource]
            with patch.object(gate, "items", side_effect=resources), patch.object(gate, "run") as run:
                gate.capture_baseline({"nodes": ["worker1"]}, path)
                run.assert_not_called()
                baseline = json.loads(path.read_text())
                self.assertEqual(baseline["clusters"], ["postgres/db"])
                self.assertEqual(baseline["pvcs"]["postgres/db-1"], ["original", "pv-1"])
                self.assertEqual(set(baseline), set(gate.baseline_groups()) | {"pvcs"})
                with self.assertRaisesRegex(gate.GateError, "inventory differs"):
                    gate.capture_baseline({"nodes": ["worker2"]}, Path(directory) / "bad.json")
                self.assertFalse((Path(directory) / "bad.json").exists())

    def test_preserve_baseline_pvc_identity_and_workloads(self):
        obj = {"metadata": {"namespace": "postgres", "name": "db"}}
        pvc = {
            "metadata": {"namespace": "postgres", "name": "db-1", "uid": "original"},
            "spec": {"volumeName": "pv-1"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            gate.inventory_baseline({"deployments": [obj]}, [pvc], path, "preflight")
            self.assertEqual(
                json.loads(path.read_text())["pvcs"]["postgres/db-1"],
                ["original", "pv-1"],
            )
            gate.inventory_baseline({"deployments": [obj]}, [pvc], path, "after")
            with self.assertRaisesRegex(gate.GateError, "missing"):
                gate.inventory_baseline({"deployments": []}, [pvc], path, "after")
            with self.assertRaisesRegex(gate.GateError, "PVC binding or UID changed"):
                gate.inventory_baseline(
                    {"deployments": [obj]},
                    [{**pvc, "spec": {"volumeName": "new-pv"}}],
                    path,
                    "after",
                )


if __name__ == "__main__":
    unittest.main()
