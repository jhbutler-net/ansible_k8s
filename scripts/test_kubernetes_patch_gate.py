"""Offline checks of maintenance guards that must never silently permit an unsafe drain."""

import importlib.util
import hashlib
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

    def test_gateway_and_service_probes_use_dns_and_preserve_scope(self):
        root = Path(__file__).resolve().parents[1]
        variables = yaml.safe_load((root / "playbooks/vars/k8s-patch.yaml").read_text())
        scope = yaml.safe_load((root / "playbooks/vars/ubuntu-fleet-rollout.yaml").read_text())
        config = {
            "gateway_probes": variables["jb_k8s_gateway_probes"],
            "legacy_gateway_probe_addresses": variables["jb_k8s_legacy_gateway_probe_addresses"],
            "service_probes": scope["jb_fleet_common"]["jb_cleanup_service_probes"],
        }
        programmed = {"status": {"conditions": [{"type": "Programmed", "status": "True"}]}}
        route = {"metadata": {"name": "test-route"}, "status": {"parents": [{"conditions": [
            {"type": "Accepted", "status": "True"},
            {"type": "ResolvedRefs", "status": "True"},
        ]}]}}

        with patch.object(gate, "items", side_effect=[[programmed, programmed], [route]]):
            with patch.object(gate, "run") as run:
                gate.check_gateways(config, "after", "master", None)
                gate.check_services(config, "after", "master", None)
                commands = [call.args[0] for call in run.call_args_list]

        self.assertTrue(all(set(probe) == {"url"} for probe in config["gateway_probes"]))
        expected_urls = [probe["url"] for probe in config["gateway_probes"]]
        expected_urls += [command[-1] for command in config["service_probes"]]
        self.assertEqual([command[-1] for command in commands], expected_urls)
        self.assertTrue(all("--resolve" not in command for command in commands))
        self.assertTrue(all("--fail" in command for command in commands))
        self.assertTrue(all("--resolve" in command for command in config["service_probes"]))

        with patch.object(gate, "items", side_effect=[[programmed, {}], [route]]):
            with patch.object(gate, "run") as run:
                with self.assertRaisesRegex(gate.GateError, "Gateway not Programmed"):
                    gate.check_gateways(config, "after", "master", None)
                run.assert_not_called()

    def test_unrelated_service_probe_resolution_is_preserved(self):
        config = {"gateway_probes": [{"resolve": "gateway.example:443:192.0.2.1"}]}
        command = ["curl", "--resolve", "other.example:443:192.0.2.2", "https://other.example/"]
        self.assertEqual(gate.gateway_curl_command(config, command), command)
        legacy = ["curl", "--resolve", "other.example:443:192.0.2.1", "https://other.example/"]
        self.assertEqual(gate.gateway_curl_command(config, legacy), ["curl", "https://other.example/"])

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

    def test_eviction_inventory_requires_ready_replicas_on_separate_nodes(self):
        db = cluster()
        db["spec"]["instances"] = 2
        first = pod()
        first["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        second = pod()
        second["metadata"]["name"] = "db-2"
        second["spec"]["nodeName"] = "worker2"
        second["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        config = {"accepted_downtime": [], "accepted_emptydir": ["postgres/Cluster/db"]}
        with patch.object(gate, "items", return_value=[]):
            inventory = gate.eviction_inventory({"worker1"}, [first, second], [], [], [db])
            self.assertEqual(inventory[0]["ready_nodes"], ["worker1"])
            self.assertTrue(inventory[0]["requires_downtime"])
            self.assertEqual(inventory[0]["emptydir_volumes"], ["scratch"])
            with self.assertRaisesRegex(gate.GateError, "Accept downtime"):
                gate.check_eviction_policy(config, {"worker1"}, [first, second], [], [], [db])
            second["status"]["conditions"][0]["status"] = "True"
            gate.check_eviction_policy(config, {"worker1"}, [first, second], [], [], [db])
            second["spec"].pop("nodeName")
            with self.assertRaisesRegex(gate.GateError, "Accept downtime"):
                gate.check_eviction_policy(config, {"worker1"}, [first, second], [], [], [db])

    def test_fleet_placement_records_blockers_without_accepting_them(self):
        selected = pod()
        selected["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        master = {
            "metadata": {"name": "master", "labels": {"node-role.kubernetes.io/control-plane": ""}},
            "spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        worker = {
            "metadata": {"name": "worker1"}, "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        mirror = pod()
        mirror["metadata"]["name"] = "api"
        mirror["metadata"]["annotations"] = {"kubernetes.io/config.mirror": "mirror"}
        mirror["spec"]["nodeName"] = "master"
        resources = {"nodes": [master, worker], "pods": [selected, mirror], "deployments": [],
                     "statefulsets": [], "clusters.postgresql.cnpg.io": [cluster()],
                     "replicasets": [], "poddisruptionbudgets": [pdb()]}
        output = io.StringIO()
        with patch.object(gate, "items", side_effect=lambda name: resources[name]), \
             patch.object(gate, "storage"), patch.object(gate, "check_request_headroom"), \
             patch.object(gate, "safe_to_stop", side_effect=gate.GateError("Ceph stop denied")), \
             redirect_stdout(output):
            gate.fleet_placement({"nodes": ["master", "worker1"], "workers": ["worker1"]})
        result = json.loads(output.getvalue())
        plan = result["nodes"]["worker1"]
        self.assertEqual(plan["downtime_owners"], ["postgres/Cluster/db"])
        self.assertEqual(plan["emptydir_volumes"], ["scratch"])
        self.assertEqual(plan["ordinary_pods"][0]["pdb_blockers"], ["postgres/db-primary"])
        self.assertFalse(plan["ceph_safe_to_stop"]["passed"])
        self.assertEqual(plan["ceph_safe_to_stop"]["blocker"], "Ceph stop denied")
        self.assertEqual(result["nodes"]["master"]["static_pods"], ["postgres/api"])
        self.assertIsNone(result["nodes"]["master"]["ceph_safe_to_stop"])

    def test_fleet_volume_approval_is_owner_specific(self):
        selected = pod()
        config = {"accepted_downtime": ["postgres/Cluster/db"], "accepted_emptydir": ["postgres/Cluster/db"],
                  "accepted_emptydir_by_owner": {"postgres/Cluster/db": ["scratch"]},
                  "accepted_hostpath_by_owner": {}}
        with patch.object(gate, "items", return_value=[]):
            gate.check_eviction_policy(config, {"worker1"}, [selected], [], [], [cluster()])
            selected["spec"]["volumes"].append({"name": "shared", "emptyDir": {}})
            with self.assertRaisesRegex(gate.GateError, "Unreviewed emptyDir volumes"):
                gate.check_eviction_policy(config, {"worker1"}, [selected], [], [], [cluster()])
            selected["spec"]["volumes"].pop()
            selected["spec"]["volumes"].append({"name": "host-storage", "hostPath": {"path": "/data"}})
            with self.assertRaisesRegex(gate.GateError, "Unreviewed hostPath volumes"):
                gate.check_eviction_policy(config, {"worker1"}, [selected], [], [], [cluster()])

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


    def test_verified_rook_failover_preserves_original_non_rook_workloads_and_pvcs(self):
        def deployment(name, ns="rook-ceph"):
            return {"metadata": {"name": name, "namespace": ns}}
        pvc = {"metadata": {"namespace": "app", "name": "data", "uid": "original"}, "spec": {"volumeName": "pv-original"}}
        osds = {"0": {"uuid": "disk0", "node": "worker6"}, "1": {"uuid": "disk1", "node": "worker7"}}
        old = {"fsid": "fsid", "cluster_uid": "cluster", "osds": osds,
               "monitors": {"j": "worker6", "k": "worker8", "l": "worker3"}, "daemon_nodes": ["worker3", "worker6", "worker7", "worker8"]}
        new = {**old, "monitors": {"j": "worker6", "k": "worker8", "m": "worker7"}, "daemon_nodes": ["worker6", "worker7", "worker8"]}
        original = [deployment("rook-ceph-mon-" + mon) for mon in old["monitors"]] + [deployment("rook-ceph-osd-" + osd) for osd in osds] + [
            deployment("rook-ceph-crashcollector-worker3"), deployment("rook-ceph-exporter-worker3"), deployment("db", "app")]
        recovered = [d for d in original if d["metadata"]["name"] not in {"rook-ceph-mon-l", "rook-ceph-crashcollector-worker3", "rook-ceph-exporter-worker3"}] + [deployment("rook-ceph-mon-m")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            policy = {"nodes": ["worker3", "worker6"], "fsid": "fsid", "cluster_uid": "cluster", "osds": osds,
                      "failover_approval": "issue-389-comment", "legacy": {"node": "worker3", "baseline_path": str(path),
                          "monitors": old["monitors"], "replacement": {"m": "worker7"}}}
            config = {"rook_failover_policy": policy}
            with patch.object(gate, "rook_topology", return_value=old):
                gate.inventory_baseline({"deployments": original}, [pvc], path, "preflight", config=config)
            baseline = json.loads(path.read_text())
            self.assertEqual(baseline["rook_topology"], old)
            with patch.object(gate, "rook_topology", return_value=new):
                gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker3")
                with self.assertRaisesRegex(gate.GateError, "app/db"):
                    gate.inventory_baseline({"deployments": [d for d in recovered if gate.identity(d) != "app/db"]}, [pvc], path, "after", config=config, node="worker3")
                with self.assertRaisesRegex(gate.GateError, "PVC binding or UID changed"):
                    gate.inventory_baseline({"deployments": recovered}, [{**pvc, "spec": {"volumeName": "different"}}], path, "after", config=config, node="worker3")
                with self.assertRaisesRegex(gate.GateError, "one-for-one"):
                    gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker6")
                with self.assertRaisesRegex(gate.GateError, "missing"):
                    gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after")
            with patch.object(gate, "rook_topology", return_value={**new, "osds": {"0": {"uuid": "changed", "node": "worker6"}}}):
                with self.assertRaisesRegex(gate.GateError, "Original Ceph osds changed"):
                    gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker3")
            with patch.object(gate, "rook_topology", return_value={**new, "daemon_nodes": old["daemon_nodes"]}):
                with self.assertRaisesRegex(gate.GateError, "crashcollector-worker3"):
                    gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker3")
            # The existing worker3 baseline predates topology capture. Its exact old and new pair is explicitly reviewed.
            baseline.pop("rook_topology")
            path.write_text(json.dumps(baseline))
            with patch.object(gate, "rook_topology", return_value=new):
                gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker3")
            with patch.object(gate, "rook_topology", return_value={**new, "monitors": {"j": "worker6", "k": "worker8", "n": "worker7"}}):
                with self.assertRaisesRegex(gate.GateError, "Legacy monitor replacement"):
                    gate.inventory_baseline({"deployments": recovered}, [pvc], path, "after", config=config, node="worker3")

    def test_rook_topology_requires_owned_ready_quorum_and_original_osd_uuid(self):
        def deployment(name, node):
            return {"metadata": {"namespace": "rook-ceph", "name": name, "ownerReferences": [
                {"controller": True, "kind": "CephCluster", "name": "rook-ceph", "uid": "cluster"}]},
                "spec": {"replicas": 1, "template": {"spec": {"nodeSelector": {"kubernetes.io/hostname": node}}}},
                "status": {"readyReplicas": 1}}
        monitors = {"j": "worker6", "k": "worker8", "m": "worker7"}
        osds = {"0": {"uuid": "disk0", "node": "worker6"}, "1": {"uuid": "disk1", "node": "worker7"}, "2": {"uuid": "disk2", "node": "worker8"}}
        deployments = [deployment("rook-ceph-mon-" + mon, node) for mon, node in monitors.items()] + [
            deployment("rook-ceph-osd-" + osd, data["node"]) for osd, data in osds.items()] + [
            deployment(f"rook-ceph-{collector}-{node}", node) for node in monitors.values() for collector in ("crashcollector", "exporter")]
        cluster = {"metadata": {"uid": "cluster", "name": "rook-ceph"}, "status": {"phase": "Ready", "ceph": {"fsid": "fsid"}}}
        pods = [{"metadata": {"labels": {"app": "rook-ceph-mon"}}, "status": {"phase": "Running"}, "spec": {"nodeName": node}} for node in monitors.values()]
        endpoints = {"data": {"mapping": json.dumps({"node": {mon: {"Name": node} for mon, node in monitors.items()}}),
                              "data": "j=ip1,k=ip2,m=ip3", "outOfQuorum": ""}}
        dump = {"osds": [{"osd": int(osd), "uuid": data["uuid"]} for osd, data in osds.items()]}
        policy = {"fsid": "fsid", "cluster_uid": "cluster", "osds": osds}
        with patch.object(gate, "storage", return_value={"fsid": "fsid", "quorum_names": list(monitors)}), \
             patch.object(gate, "items", side_effect=lambda resource, namespace: [cluster] if resource.startswith("cephclusters") else pods), \
             patch.object(gate, "kube", return_value=json.dumps(endpoints)), patch.object(gate, "ceph", return_value=json.dumps(dump)) as ceph:
            self.assertEqual(gate.rook_topology({}, deployments, policy)["monitors"], monitors)
            ceph.return_value = json.dumps({"osds": [{**osd, "uuid": "wrong"} for osd in dump["osds"]]})
            with self.assertRaisesRegex(gate.GateError, "OSD disk UUID"):
                gate.rook_topology({}, deployments, policy)
            ceph.return_value = json.dumps(dump)
            with self.assertRaisesRegex(gate.GateError, "Rook-managed deployment missing"):
                gate.rook_topology({}, [d for d in deployments if not d["metadata"]["name"].endswith("exporter-worker7")], policy)


    def test_exact_approved_iteration_retirement_preserves_original_baseline_and_other_pvcs(self):
        def obj(namespace, name):
            return {"metadata": {"namespace": namespace, "name": name}}

        def pvc(namespace, name, uid, volume):
            return {"metadata": {"namespace": namespace, "name": name, "uid": uid}, "spec": {"volumeName": volume}}

        original = {"deployments": [obj("iteration-test", "api"), obj("app", "api")],
                    "clusters": [obj("iteration-test", "db"), obj("app", "db")]}
        pvcs = [pvc("iteration-test", "db-1", "retired-uid", "retired-volume"), pvc("app", "db-1", "app-uid", "app-volume")]
        recovered = {"deployments": [obj("app", "api")], "clusters": [obj("app", "db")]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            gate.inventory_baseline(original, pvcs, path, "preflight")
            baseline = path.read_bytes()
            policy = {"node": "master", "baseline_path": str(path), "baseline_sha256": hashlib.sha256(baseline).hexdigest(),
                      "namespaces": ["iteration-test"], "resources": {"deployments": ["iteration-test/api"], "clusters": ["iteration-test/db"]},
                      "pvcs": {"iteration-test/db-1": ["retired-uid", "retired-volume"]}, "retirement_approval": "issue-389-comment"}
            cfg = {"retired_iterations_policy": policy}
            with patch.object(gate, "items", return_value=[{"metadata": {"name": "app"}}]):
                gate.inventory_baseline(recovered, [pvcs[1]], path, "after", config=cfg, node="master")
                self.assertEqual(path.read_bytes(), baseline)
                with self.assertRaisesRegex(gate.GateError, "app/api"):
                    gate.inventory_baseline({**recovered, "deployments": []}, [pvcs[1]], path, "after", config=cfg, node="master")
                with self.assertRaisesRegex(gate.GateError, "PVC binding or UID changed"):
                    gate.inventory_baseline(recovered, [], path, "after", config=cfg, node="master")
                with self.assertRaisesRegex(gate.GateError, "PVC binding or UID changed"):
                    gate.inventory_baseline(recovered, [pvc("app", "db-1", "new-uid", "app-volume")], path, "after", config=cfg, node="master")
                with self.assertRaisesRegex(gate.GateError, "Retired namespace still contains PVCs"):
                    gate.inventory_baseline(recovered, pvcs, path, "after", config=cfg, node="master")
                with self.assertRaisesRegex(gate.GateError, "protected baseline"):
                    gate.inventory_baseline(recovered, [pvcs[1]], path, "after", config=cfg, node="worker")
                path.write_bytes(baseline + b" ")
                with self.assertRaisesRegex(gate.GateError, "protected baseline"):
                    gate.inventory_baseline(recovered, [pvcs[1]], path, "after", config=cfg, node="master")
                path.write_bytes(baseline)
                incomplete = {**policy, "resources": {"deployments": ["iteration-test/api"]}}
                with self.assertRaisesRegex(gate.GateError, "retired clusters identities"):
                    gate.inventory_baseline(recovered, [pvcs[1]], path, "after", config={"retired_iterations_policy": incomplete}, node="master")
            with patch.object(gate, "items", return_value=[{"metadata": {"name": "iteration-test"}}]):
                with self.assertRaisesRegex(gate.GateError, "namespace still exists or was recreated"):
                    gate.inventory_baseline(recovered, [pvcs[1]], path, "after", config=cfg, node="master")


if __name__ == "__main__":
    unittest.main()
