"""Offline checks of maintenance guards that must never silently permit an unsafe drain."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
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
