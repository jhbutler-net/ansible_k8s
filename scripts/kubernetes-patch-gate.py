#!/usr/bin/env python3
"""Owner-side validation for the serial TinyDev Kubernetes patch rollout."""

import argparse
from contextlib import redirect_stdout
import io
import datetime as dt
import hashlib
import json
import os
from decimal import Decimal
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import urlencode

KUBE = ["kubectl", "--kubeconfig=/etc/kubernetes/admin.conf"]
CANARY_IMAGE = "docker.io/library/busybox:1.37.0@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"


class GateError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise GateError(message)


def run(argv, *, timeout=90, payload=None):
    result = subprocess.run(
        argv,
        input=payload,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        # Avoid echoing arbitrary stdout (it can include sensitive API data).
        raise GateError(
            f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed ({result.returncode}): {result.stderr.strip()[:500]}"
        )
    return result.stdout.strip()


def kube(*args, **kwargs):
    return run([*KUBE, *args], **kwargs)


def items(resource, namespace=None):
    scope = ["-n", namespace] if namespace else ["-A"]
    return json.loads(kube("get", resource, *scope, "-o", "json"))["items"]


def identity(obj):
    metadata = obj["metadata"]
    return f"{metadata.get('namespace', '_cluster')}/{metadata['name']}"


def ready(obj, condition="Ready"):
    return any(
        c["type"] == condition and c["status"] == "True"
        for c in obj.get("status", {}).get("conditions", [])
    )


def controller(obj):
    return next(
        (
            ref
            for ref in obj["metadata"].get("ownerReferences", [])
            if ref.get("controller")
        ),
        None,
    )


def matches_selector(labels, selector):
    if any(
        labels.get(key) != value
        for key, value in selector.get("matchLabels", {}).items()
    ):
        return False
    for expression in selector.get("matchExpressions", []):
        key, op = expression["key"], expression["operator"]
        values = expression.get("values", [])
        if op == "In" and labels.get(key) not in values:
            return False
        if op == "NotIn" and labels.get(key) in values:
            return False
        if op == "Exists" and key not in labels:
            return False
        if op == "DoesNotExist" and key in labels:
            return False
        require(
            op in {"In", "NotIn", "Exists", "DoesNotExist"},
            f"Unsupported PDB selector operator {op}",
        )
    return True


def evictable_pod(pod):
    owner = controller(pod)
    return (
        pod["status"]["phase"] not in {"Succeeded", "Failed"}
        and not (owner and owner["kind"] == "DaemonSet")
        and "kubernetes.io/config.mirror" not in pod["metadata"].get("annotations", {})
    )


def resource_quantity(value):
    """Parse the Kubernetes CPU/memory quantities used in node and pod requests."""
    match = re.fullmatch(
        r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))([a-zA-Z]*|[eE][+-]?[0-9]+)",
        str(value),
    )
    require(match, f"Cannot parse resource quantity {value}")
    number, suffix = match.groups()
    scales = {
        "": 1,
        "n": Decimal("1e-9"),
        "u": Decimal("1e-6"),
        "m": Decimal("1e-3"),
        "k": 1000,
        "K": 1000,
        "M": 10**6,
        "G": 10**9,
        "T": 10**12,
        "P": 10**15,
        "E": 10**18,
        "Ki": 2**10,
        "Mi": 2**20,
        "Gi": 2**30,
        "Ti": 2**40,
        "Pi": 2**50,
        "Ei": 2**60,
    }
    if re.fullmatch(r"[eE][+-]?[0-9]+", suffix):
        return Decimal(number) * Decimal(10) ** int(suffix[1:])
    require(suffix in scales, f"Unknown resource quantity suffix {suffix}")
    return Decimal(number) * scales[suffix]


def pod_request(pod, resource):
    def request(container):
        return resource_quantity(
            container.get("resources", {}).get("requests", {}).get(resource, 0)
        )

    spec = pod["spec"]
    regular = sum((request(container) for container in spec["containers"]), Decimal(0))
    restartable = Decimal(0)
    init_peak = Decimal(0)
    for container in spec.get("initContainers", []):
        if container.get("restartPolicy") == "Always":
            restartable += request(container)
            init_peak = max(init_peak, restartable)
        else:
            init_peak = max(init_peak, restartable + request(container))
    pod_level = resource_quantity(
        spec.get("resources", {}).get("requests", {}).get(resource, 0)
    )
    return max(regular + restartable, init_peak, pod_level) + resource_quantity(
        spec.get("overhead", {}).get(resource, 0)
    )


def check_request_headroom(nodes, pods, workers):
    """Reject proven insufficient aggregate N-1 request capacity (scheduler constraints remain separate)."""
    worker_names = {
        obj["metadata"]["name"]
        for obj in nodes
        if "node-role.kubernetes.io/control-plane"
        not in obj["metadata"].get("labels", {})
    }
    for target in workers:
        others = worker_names - {target}
        for resource in ("cpu", "memory"):
            capacity = sum(
                (
                    resource_quantity(obj["status"]["allocatable"][resource])
                    for obj in nodes
                    if obj["metadata"]["name"] in others
                ),
                Decimal(0),
            )
            used = sum(
                (
                    pod_request(pod, resource)
                    for pod in pods
                    if pod["status"]["phase"] not in {"Succeeded", "Failed"}
                    and pod["spec"].get("nodeName") in others
                ),
                Decimal(0),
            )
            movable = sum(
                (
                    pod_request(pod, resource)
                    for pod in pods
                    if evictable_pod(pod)
                    and pod["spec"].get("nodeName") == target
                    and not (
                        pod["metadata"]["namespace"] == "rook-ceph"
                        and pod["metadata"].get("labels", {}).get("app")
                        in {
                            "rook-ceph-mon",
                            "rook-ceph-osd",
                            "rook-ceph-crashcollector",
                            "rook-ceph-exporter",
                        }
                    )
                ),
                Decimal(0),
            )
            require(
                used + movable <= capacity,
                f"Insufficient aggregate {resource} request headroom to drain {target}",
            )
            print(f"{target}: {resource} requested={used + movable}, allocatable={capacity}")


def eviction_inventory(workers, pods, deployments, statefulsets, clusters):
    """Describe every active ordinary pod affected by a worker drain."""
    replicasets = {identity(rs): rs for rs in items("replicasets")}
    controllers = {
        (kind, identity(obj)): obj
        for kind, group in (
            ("Deployment", deployments),
            ("StatefulSet", statefulsets),
            ("Cluster", clusters),
        )
        for obj in group
    }
    pdbs = items("poddisruptionbudgets")
    ready_owner_nodes = {}
    owner_by_pod = {}
    for pod in pods:
        if not evictable_pod(pod):
            continue
        ns = pod["metadata"]["namespace"]
        owner = controller(pod)
        if owner and owner["kind"] == "ReplicaSet":
            rs = replicasets.get(f"{ns}/{owner['name']}")
            owner = controller(rs) if rs else owner
        key = (
            f"{ns}/{owner['kind']}/{owner['name']}"
            if owner
            else f"{ns}/Pod/{pod['metadata']['name']}"
        )
        owner_by_pod[identity(pod)] = (key, owner)
        node = pod["spec"].get("nodeName")
        ready_owner_nodes.setdefault(key, set())
        if node and ready(pod):
            ready_owner_nodes[key].add(node)
    inventory = []
    for pod in pods:
        node = pod["spec"].get("nodeName")
        if identity(pod) not in owner_by_pod or node not in workers:
            continue
        key, owner = owner_by_pod[identity(pod)]
        ns = pod["metadata"]["namespace"]
        supported = owner is not None and owner["kind"] in {"Deployment", "StatefulSet", "Cluster"}
        obj = controllers.get((owner["kind"], f"{ns}/{owner['name']}")) if supported else None
        replicas = obj["spec"].get("instances" if owner["kind"] == "Cluster" else "replicas", 1) if obj else None
        volumes = pod["spec"].get("volumes", [])
        pdb_blockers = []
        for pdb in pdbs:
            if pdb["metadata"]["namespace"] != ns:
                continue
            selector = pdb["spec"].get("selector")
            if selector is not None and matches_selector(pod["metadata"].get("labels", {}), selector):
                if pdb.get("status", {}).get("disruptionsAllowed", 0) < 1:
                    pdb_blockers.append(identity(pdb))
        inventory.append({
            "pod": identity(pod),
            "node": node,
            "owner": key,
            "supported_controller": supported,
            "controller_found": obj is not None,
            "replicas": replicas,
            "ready_nodes": sorted(ready_owner_nodes[key]),
            "requires_downtime": (replicas is None or replicas < 2 or len(ready_owner_nodes[key]) < 2),
            "emptydir_volumes": sorted(volume["name"] for volume in volumes if "emptyDir" in volume),
            "pvc_claims": sorted(volume["persistentVolumeClaim"]["claimName"] for volume in volumes if "persistentVolumeClaim" in volume),
            "hostpath_volumes": sorted(volume["name"] for volume in volumes if "hostPath" in volume),
            "pdb_blockers": sorted(pdb_blockers),
        })
    return sorted(inventory, key=lambda entry: (entry["node"], entry["owner"], entry["pod"]))


def check_eviction_policy(config, workers, pods, deployments, statefulsets, clusters):
    """Identify all affected owners, singleton outages, emptyDir and PDB blockers."""
    accepted = set(config["accepted_downtime"])
    emptydir_accepted = set(config["accepted_emptydir"])
    emptydir_by_owner = config.get("accepted_emptydir_by_owner")
    hostpath_by_owner = config.get("accepted_hostpath_by_owner")
    errors = set()
    for entry in eviction_inventory(workers, pods, deployments, statefulsets, clusters):
        key = entry["owner"]
        if not entry["supported_controller"]:
            errors.add(f"Unmanaged or job workload must finish/be resolved before drain: {key}")
            continue
        require(entry["controller_found"], f"Cannot establish controller for {key}")
        if entry["requires_downtime"] and key not in accepted:
            errors.add(f"Accept downtime or provide distributed ready replicas: {key}")
        if entry["emptydir_volumes"] and key not in emptydir_accepted:
            errors.add(f"Review emptyDir discard and list owner: {key}")
        if emptydir_by_owner is not None:
            unreviewed = set(entry["emptydir_volumes"]) - set(emptydir_by_owner.get(key, []))
            if unreviewed:
                errors.add(f"Unreviewed emptyDir volumes for {key}: {sorted(unreviewed)}")
        if hostpath_by_owner is not None:
            unreviewed = set(entry["hostpath_volumes"]) - set(hostpath_by_owner.get(key, []))
            if unreviewed:
                errors.add(f"Unreviewed hostPath volumes for {key}: {sorted(unreviewed)}")
        for pdb in entry["pdb_blockers"]:
            errors.add(f"PDB blocks {key}: {pdb}")
    if errors:
        raise GateError("Eviction prerequisites:\n" + "\n".join(sorted(errors)))


def etcd_pod():
    pods = json.loads(
        kube("get", "pods", "-n", "kube-system", "-l", "component=etcd", "-o", "json")
    )["items"]
    require(len(pods) == 1, "Expected exactly one stacked etcd pod")
    return pods[0]


def etcd_image(pod=None):
    """Use the running stacked member's exact, locally cached image."""
    if pod is None:
        pod = etcd_pod()
    containers = [
        container
        for container in pod.get("status", {}).get("containerStatuses", [])
        if container["name"] == "etcd" and container.get("ready")
    ]
    require(len(containers) == 1, "Stacked etcd container is not ready")
    image = containers[0].get("imageID", "")
    require(
        re.fullmatch(r"registry\.k8s\.io/etcd@sha256:[0-9a-f]{64}", image),
        "Expected the running etcd image to have an immutable registry digest",
    )
    images = run(["ctr", "--namespace", "k8s.io", "images", "ls", "-q"]).splitlines()
    require(image in images, f"Running etcd digest is not cached by that name: {image}")
    return image


def etcd_tool(image, tool, *args, online=False, endpoint="https://127.0.0.1:2379", directory=None, timeout=90):
    """Run a disposable client container, mounting only its required host files."""
    command = [
        "ctr",
        "--timeout", f"{timeout}s",
        "--namespace", "k8s.io",
        "run", "--rm", "--user", "0:0",
    ]
    if online:
        command.extend(
            ["--net-host", "--env", f"ETCDCTL_ENDPOINTS={endpoint}"]
        )
        for variable, filename in (
            ("ETCDCTL_CACERT", "ca.crt"),
            ("ETCDCTL_CERT", "healthcheck-client.crt"),
            ("ETCDCTL_KEY", "healthcheck-client.key"),
        ):
            target = f"/run/etcd-client/{filename}"
            command.extend(
                [
                    "--mount",
                    f"type=bind,src=/etc/kubernetes/pki/etcd/{filename},dst={target},options=bind:ro",
                    "--env",
                    f"{variable}={target}",
                ]
            )
    if directory is not None:
        command.extend(
            ["--mount", f"type=bind,src={directory},dst=/backup,options=rbind:rw"]
        )
    command.extend([image, f"tinydev-etcd-{uuid.uuid4().hex}", tool, *args])
    return run(command, timeout=timeout + 30)


def etcd_health():
    pod = etcd_pod()
    image = etcd_image(pod)
    endpoint = pod["metadata"].get("annotations", {}).get("kubeadm.kubernetes.io/etcd.advertise-client-urls")
    require(
        endpoint == f"https://{pod['status']['hostIP']}:2379",
        "Etcd advertised client endpoint does not match its host IP",
    )
    # Kubeadm discovers this advertised endpoint, so verify its TLS and member access.
    status = json.loads(
        etcd_tool(image, "etcdctl", "endpoint", "status", "-w", "json", online=True, endpoint=endpoint)
    )
    members = json.loads(
        etcd_tool(image, "etcdctl", "member", "list", "-w", "json", online=True, endpoint=endpoint)
    )
    require(
        len(status) == 1 and len(members["members"]) == 1,
        "Expected one stacked etcd member",
    )
    require(not status[0]["Status"].get("errors"), "etcd reports endpoint errors")
    member = members["members"][0]
    require(member.get("clientURLs") == [endpoint], "Etcd member advertises an unexpected endpoint")
    expected_peer = f"https://{pod['status']['hostIP']}:2380"
    require(
        member.get("peerURLs") == [expected_peer],
        f"Etcd registered peer URLs {member.get('peerURLs')} do not match {expected_peer}",
    )
    etcd_tool(image, "etcdctl", "endpoint", "health", online=True, endpoint=endpoint)
    etcd_tool(image, "etcdctl", "endpoint", "health", online=True)
    require(
        not etcd_tool(image, "etcdctl", "alarm", "list", online=True), "etcd has active alarms"
    )
    server_version = status[0]["Status"]["version"]
    for tool in ("etcdctl", "etcdutl"):
        version = etcd_tool(image, tool, "version").splitlines()[0].split()[-1]
        require(version == server_version, f"{tool} {version} does not match etcd {server_version}")
    print(f"etcd {server_version}: member healthy at {endpoint}, peer {expected_peer}; no alarms; tools matched")
    return image


def backup(directory, config=None):
    """Create a private host backup; prove the etcd snapshot is restorable offline."""
    config = config or {}
    image = etcd_health() if enabled(config, "etcd") else etcd_image()
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.umask(0o077)
    snapshot = directory / "etcd.db"
    etcd_tool(
        image, "etcdctl", "snapshot", "save", "/backup/etcd.db",
        online=True, directory=directory, timeout=900,
    )
    snapshot.chmod(0o600)
    if enabled(config, "backup-validation"):
        etcd_tool(
            image, "etcdutl", "snapshot", "status", "/backup/etcd.db", "-w", "json",
            directory=directory,
        )
        with tempfile.TemporaryDirectory(dir=directory, prefix="restore-check-") as temporary:
            restored = Path(temporary) / "data"
            etcd_tool(
                image, "etcdutl", "snapshot", "restore", "/backup/etcd.db", "--data-dir",
                f"/backup/{Path(temporary).name}/data", directory=directory, timeout=900,
            )
            require(
                (restored / "member/snap/db").is_file(),
                "Offline etcd restore did not produce a database",
            )
        print("Snapshot status and offline etcd restore verified.")
    else:
        print("[SKIP] backup-validation: disabled by operator")
    recovery_paths = ["etc/kubernetes", "var/lib/kubelet/config.yaml",
                      "var/lib/kubelet/kubeadm-flags.env", "etc/containerd/config.toml"]
    if config.get("host_release_recovery"):
        recovery_paths.extend(path for path in (
            "etc/fstab", "etc/netplan", "etc/hostname", "etc/hosts", "etc/ssh", "etc/machine-id",
            "etc/apt", "etc/default/grub", "boot/grub/grub.cfg", "boot/efi/EFI/ubuntu",
            "etc/systemd/system/kubelet.service.d",
        ) if Path("/").joinpath(path).exists())
    run(["tar", "-czf", str(directory / "host-config.tar.gz"), "-C", "/", *recovery_paths], timeout=900)
    print(
        f"Saved etcd snapshot using {image}; protected the host configuration."
    )


def ceph(config, *args):
    return run([*config["ceph_command"], *args])


def storage(config, node=None):
    status = json.loads(ceph(config, "status", "-f", "json"))
    checks = set(status["health"].get("checks", {}))
    require(
        checks <= set(config["accepted_ceph_warnings"]),
        f"New/unaccepted Ceph warnings: {sorted(checks)}",
    )
    require(
        status["health"]["status"] in {"HEALTH_OK", "HEALTH_WARN"}, "Ceph unhealthy"
    )
    monmap = status["monmap"]
    require(
        monmap["num_mons"] == 3 and len(status["quorum"]) == 3,
        "Ceph monitor quorum incomplete",
    )
    osds = status["osdmap"]
    require(
        osds["num_osds"] == osds["num_up_osds"] == osds["num_in_osds"] == 3,
        "Ceph OSDs not all up/in",
    )
    pgmap = status["pgmap"]
    require(
        pgmap["num_pgs"] > 0
        and all(p["state_name"] == "active+clean" for p in pgmap["pgs_by_state"]),
        "Ceph PGs not all active+clean",
    )
    require(
        sum(p["count"] for p in pgmap["pgs_by_state"]) == pgmap["num_pgs"],
        "Ceph PG count mismatch",
    )
    osd_df = json.loads(ceph(config, "osd", "df", "-f", "json"))
    for osd in osd_df["nodes"]:
        if osd.get("type") == "osd":
            print(f"OSD {osd['id']}: {osd['utilization']}% utilized")
            require(
                osd["utilization"] < int(config["max_osd_utilization_percent"]),
                f"OSD {osd['id']} exceeds approved utilization",
            )
    print(f"Ceph {status['health']['status']}; warnings={sorted(checks)}; quorum={status['quorum']}; "
          f"OSDs up/in={osds['num_up_osds']}/{osds['num_in_osds']}; PGs active+clean={pgmap['num_pgs']}")
    if node:
        safe_to_stop(config, node)
    return status


def safe_to_stop(config, node):
    osd_ids = []
    mon_ids = []
    for pod in items("pods", "rook-ceph"):
        if (
            pod["spec"].get("nodeName") != node
            or pod["status"]["phase"] != "Running"
        ):
            continue
        labels = pod["metadata"].get("labels", {})
        if labels.get("app") == "rook-ceph-osd":
            osd_ids.append(labels["ceph-osd-id"])
        if labels.get("app") == "rook-ceph-mon":
            mon_ids.append(labels["mon"])
    if osd_ids:
        ceph(config, "osd", "ok-to-stop", *sorted(set(osd_ids)))
    if mon_ids:
        ceph(config, "mon", "ok-to-stop", *sorted(set(mon_ids)))
    print(f"{node}: Ceph safe-to-stop passed for OSDs {osd_ids}, monitors {mon_ids}")


def capture_check(check, *args):
    """Capture a report-only gate without treating a blocker as an approval."""
    output = io.StringIO()
    try:
        with redirect_stdout(output):
            check(*args)
    except (GateError, subprocess.TimeoutExpired, OSError) as error:
        return {"passed": False, "detail": output.getvalue().strip(), "blocker": str(error)}
    return {"passed": True, "detail": output.getvalue().strip(), "blocker": ""}


def fleet_placement(config):
    nodes = items("nodes")
    pods = items("pods")
    target_nodes = config["nodes"]
    inventory = eviction_inventory(set(target_nodes), pods, items("deployments"), items("statefulsets"),
                                   items("clusters.postgresql.cnpg.io"))
    report = {"ceph_health": capture_check(storage, config), "nodes": {}}
    for node in nodes:
        name = node["metadata"]["name"]
        if name not in target_nodes:
            continue
        entries = [entry for entry in inventory if entry["node"] == name]
        worker = name in config["workers"]
        report["nodes"][name] = {
            "worker": worker,
            "ready": ready(node),
            "cordoned": node["spec"].get("unschedulable", False),
            "ordinary_pods": entries,
            "downtime_owners": sorted({entry["owner"] for entry in entries if entry["requires_downtime"]}),
            "emptydir_owners": sorted({entry["owner"] for entry in entries if entry["emptydir_volumes"]}),
            "emptydir_volumes": sorted({volume for entry in entries for volume in entry["emptydir_volumes"]}),
            "static_pods": sorted(identity(pod) for pod in pods if pod["spec"].get("nodeName") == name
                                  and "kubernetes.io/config.mirror" in pod["metadata"].get("annotations", {})),
            "capacity": capture_check(check_request_headroom, nodes, pods, {name}) if worker else None,
            "ceph_safe_to_stop": capture_check(safe_to_stop, config, name) if worker else None,
        }
    print(json.dumps(report, indent=2))


def velero(config):
    locations = items("backupstoragelocations.velero.io", "velero")
    require(
        locations
        and all(obj.get("status", {}).get("phase") == "Available" for obj in locations),
        "Velero backup locations unavailable",
    )
    backups = items("backups.velero.io", "velero")
    restores = items("restores.velero.io", "velero")
    active = {
        "New",
        "InProgress",
        "WaitingForPluginOperations",
        "WaitingForPluginOperationsPartiallyFailed",
        "Finalizing",
        "FinalizingafterPluginOperations",
    }
    require(
        not any(
            obj.get("status", {}).get("phase", "New") in active
            for obj in backups + restores
        ),
        "Velero backup or restore currently active",
    )
    completed = [
        obj["status"]["completionTimestamp"]
        for obj in backups
        if obj["status"].get("phase") == "Completed"
        and obj["status"].get("errors", 0) == 0
        and obj["metadata"]["name"].startswith(config["backup_schedule"] + "-")
        and obj["status"].get("completionTimestamp")
    ]
    require(completed, "No complete Velero backup")
    latest = max(
        dt.datetime.fromisoformat(value.replace("Z", "+00:00")) for value in completed
    )
    require(
        dt.datetime.now(dt.timezone.utc) - latest
        <= dt.timedelta(hours=int(config["max_backup_age_hours"])),
        "Latest completed Velero backup is older than approved RPO",
    )
    require(
        any(
            obj["metadata"]["name"] == config["verified_restore"]
            and obj.get("status", {}).get("phase") == "Completed"
            and obj["status"].get("errors", 0) == 0
            for obj in restores
        ),
        "Approved application-data restore record is not complete",
    )
    print(f"Velero: {len(locations)} locations Available; latest backup {latest}; verified restore {config['verified_restore']}")


def check_singletons(config, clusters):
    by_name = {identity(obj): obj for obj in clusters}
    pdbs = items("poddisruptionbudgets")
    errors = []
    for name in config["singleton_databases"]:
        obj = by_name.get(name)
        if obj is None:
            errors.append(f"Expected singleton database missing: {name}")
            continue
        spec = obj["spec"]
        if spec.get("instances") != 1 or spec.get("enablePDB") is not False:
            errors.append(
                f"Set reviewed owner configuration instances=1, enablePDB=false: {name}"
            )
        if spec.get("nodeMaintenanceWindow", {}).get("reusePVC") is False:
            errors.append(f"Unsafe PVC reuse setting: {name}")
        ns, cluster = name.split("/", 1)
        for pdb in pdbs:
            labels = (pdb["spec"].get("selector") or {}).get("matchLabels", {})
            if (
                pdb["metadata"]["namespace"] == ns
                and labels.get("cnpg.io/cluster") == cluster
            ):
                errors.append(f"CNPG has not removed generated PDB: {identity(pdb)}")
    require(
        not errors, "Singleton availability policy prerequisites:\n" + "\n".join(errors)
    )


def rook_owned_ready(deployment, cluster_uid, node):
    require(deployment, "Expected Rook-managed deployment missing")
    owner = controller(deployment) or {}
    require(owner.get("kind") == "CephCluster" and owner.get("name") == "rook-ceph"
            and owner.get("uid") == cluster_uid, f"Unexpected Rook deployment ownership: {identity(deployment)}")
    require(deployment["spec"]["template"]["spec"].get("nodeSelector", {}).get("kubernetes.io/hostname") == node,
            f"Unexpected Rook deployment node: {identity(deployment)}")
    require(deployment["spec"].get("replicas", 1) == deployment.get("status", {}).get("readyReplicas", 0) == 1,
            f"Rook deployment not Ready: {identity(deployment)}")


def rook_topology(config, deployments, policy):
    """Validate live Ceph identity, quorum, disk identity and daemon coverage."""
    status = storage(config)
    clusters = items("cephclusters.ceph.rook.io", "rook-ceph")
    require(len(clusters) == 1, "Expected one Rook CephCluster")
    cluster = clusters[0]
    uid = cluster["metadata"]["uid"]
    require(uid == policy["cluster_uid"] and cluster["metadata"]["name"] == "rook-ceph"
            and status["fsid"] == policy["fsid"] == cluster["status"]["ceph"]["fsid"],
            "Ceph cluster identity differs from the reviewed cluster")
    require(cluster["status"]["phase"] == "Ready", "Rook CephCluster is not Ready")
    endpoints = json.loads(kube("get", "configmap", "rook-ceph-mon-endpoints", "-n", "rook-ceph", "-o", "json"))["data"]
    mapping = json.loads(endpoints["mapping"])["node"]
    monitors = {name: value["Name"] for name, value in mapping.items()}
    endpoint_names = {entry.split("=", 1)[0] for entry in endpoints["data"].split(",") if entry}
    require(len(monitors) == 3 and len(set(monitors.values())) == 3 and
            set(monitors) == set(status["quorum_names"]) == endpoint_names and not endpoints.get("outOfQuorum"),
            "Rook monitor endpoints, placement and live quorum differ")
    by_name = {identity(obj): obj for obj in deployments}
    for mon, node in monitors.items():
        rook_owned_ready(by_name.get(f"rook-ceph/rook-ceph-mon-{mon}"), uid, node)
    osd_dump = json.loads(ceph(config, "osd", "dump", "-f", "json"))
    osds = {}
    for osd in osd_dump["osds"]:
        osd_id = str(osd["osd"])
        deployment = by_name.get(f"rook-ceph/rook-ceph-osd-{osd_id}")
        require(deployment, f"Original OSD deployment missing for {osd_id}")
        node = deployment["spec"]["template"]["spec"].get("nodeSelector", {}).get("kubernetes.io/hostname")
        rook_owned_ready(deployment, uid, node)
        osds[osd_id] = {"uuid": osd["uuid"], "node": node}
    require(osds == policy["osds"], "Ceph OSD disk UUID or placement changed")
    daemon_apps = {"rook-ceph-mon", "rook-ceph-osd", "rook-ceph-mgr", "rook-ceph-rgw", "rook-ceph-mds", "rook-ceph-nfs"}
    daemon_nodes = {pod["spec"]["nodeName"] for pod in items("pods", "rook-ceph")
                    if pod["metadata"].get("labels", {}).get("app") in daemon_apps
                    and pod["status"]["phase"] == "Running" and pod["spec"].get("nodeName")}
    require((set(monitors.values()) | {value["node"] for value in osds.values()}) <= daemon_nodes,
            "Ceph monitor or OSD daemon placement is incomplete")
    for node in daemon_nodes:
        for collector in ("crashcollector", "exporter"):
            rook_owned_ready(by_name.get(f"rook-ceph/rook-ceph-{collector}-{node}"), uid, node)
    print(f"Ceph identity verified: FSID {status['fsid']}, monitors {monitors}, OSDs {sorted(osds)}, collectors on {sorted(daemon_nodes)}")
    return {"fsid": status["fsid"], "cluster_uid": uid, "monitors": monitors, "osds": osds, "daemon_nodes": sorted(daemon_nodes)}


def approved_rook_substitution(original, current, policy, node, baseline_path):
    """Allow only a one-for-one Rook failover of the selected node's monitor."""
    require(node in policy["nodes"], "Rook failover approval does not cover this node")
    before = original.get("rook_topology")
    legacy = policy["legacy"]
    if before is None:
        require(node == legacy["node"] and str(baseline_path) == legacy["baseline_path"],
                "The original Ceph topology was not captured and no exact legacy recovery is approved")
        before = {"fsid": policy["fsid"], "cluster_uid": policy["cluster_uid"], "osds": policy["osds"], "monitors": legacy["monitors"]}
        require(all(f"rook-ceph/rook-ceph-mon-{mon}" in original["deployments"] for mon in before["monitors"]),
                "Legacy baseline does not contain all reviewed original monitor deployments")
        require(all(f"rook-ceph/rook-ceph-osd-{osd}" in original["deployments"] for osd in before["osds"]),
                "Legacy baseline does not contain all reviewed original OSD deployments")
    for key in ("fsid", "cluster_uid", "osds"):
        require(before[key] == current[key], f"Original Ceph {key} changed")
    old_mons, new_mons = before["monitors"], current["monitors"]
    if old_mons == new_mons:
        return set()
    retired = set(old_mons) - set(new_mons)
    added = set(new_mons) - set(old_mons)
    require(len(retired) == len(added) == 1 and all(old_mons[mon] == node for mon in retired)
            and all(old_mons[mon] == new_mons[mon] for mon in set(old_mons) & set(new_mons)),
            "Monitor change is not a one-for-one Rook failover of the selected drained node")
    if original.get("rook_topology") is None:
        require({mon: new_mons[mon] for mon in added} == legacy["replacement"],
                "Legacy monitor replacement differs from the reviewed pair")
    allowed = {f"rook-ceph/rook-ceph-mon-{mon}" for mon in retired}
    if node not in current["daemon_nodes"]:
        allowed.update(f"rook-ceph/rook-ceph-{collector}-{node}" for collector in ("crashcollector", "exporter"))
    print(f"Approved Rook failover {sorted(retired)} -> {sorted(added)}; retired deployment identities: {sorted(allowed)}; {policy['failover_approval']}")
    return allowed


def approved_iteration_retirement(original, current, policy, node, baseline_path, baseline_sha256):
    """Recognize exact owner-confirmed deletions without changing the protected baseline."""
    require(node == policy["node"] and str(baseline_path) == policy["baseline_path"] and
            baseline_sha256 == policy["baseline_sha256"], "Retired iteration approval differs from the original protected baseline")
    namespaces = set(policy["namespaces"])
    live_namespaces = {obj["metadata"]["name"] for obj in items("namespaces")}
    require(namespaces.isdisjoint(live_namespaces), "An approved retired iteration namespace still exists or was recreated")
    require(set(policy["resources"]) <= set(original), "Reviewed retired resource groups differ from the baseline")
    allowed = {}
    for group in current:
        if group in {"pvcs", "rook_topology"}:
            continue
        reviewed = set(policy["resources"].get(group, []))
        original_retired = {name for name in original[group] if name.split("/", 1)[0] in namespaces}
        require(original_retired == reviewed, f"Original retired {group} identities differ from the reviewed list")
        require(not any(name.split("/", 1)[0] in namespaces for name in current[group]),
                f"Retired namespace still contains {group}")
        allowed[group] = reviewed
    original_pvcs = {name: binding for name, binding in original["pvcs"].items() if name.split("/", 1)[0] in namespaces}
    require(original_pvcs == policy["pvcs"], "Original retired PVC identities or bindings differ from the reviewed list")
    require(not any(name.split("/", 1)[0] in namespaces for name in current["pvcs"]), "Retired namespace still contains PVCs")
    print(f"Approved retired iteration namespaces {sorted(namespaces)}; {sum(map(len, allowed.values()))} original resource identities and "
          f"{len(original_pvcs)} exact PVC bindings absent; {policy['retirement_approval']}")
    return allowed, set(original_pvcs)


def inventory_baseline(groups, pvcs, baseline_path, phase, config=None, node=None):
    """Keep object identities and PVC bindings from the initial approved preflight."""
    if not baseline_path:
        return
    baseline_path = Path(baseline_path)
    current = {
        name: sorted(identity(obj) for obj in objects)
        for name, objects in groups.items()
    }
    current["pvcs"] = {
        identity(obj): [obj["metadata"]["uid"], obj["spec"].get("volumeName")]
        for obj in pvcs
    }
    policy = (config or {}).get("rook_failover_policy")
    if policy:
        current["rook_topology"] = rook_topology(config, groups["deployments"], policy)
    if phase == "preflight":
        os.umask(0o077)
        with baseline_path.open("x") as stream:
            json.dump(current, stream)
    else:
        baseline_bytes = baseline_path.read_bytes()
        original = json.loads(baseline_bytes)
        retirement = (config or {}).get("retired_iterations_policy")
        retired, retired_pvcs = approved_iteration_retirement(original, current, retirement, node, baseline_path,
                                                              hashlib.sha256(baseline_bytes).hexdigest()) if retirement else ({}, set())
        allowed = approved_rook_substitution(original, current["rook_topology"], policy, node, baseline_path) if policy else set()
        for name in groups:
            missing = set(original[name]) - set(current[name]) - retired.get(name, set())
            if name == "deployments":
                missing -= allowed
            require(not missing, f"Previously healthy {name} missing: {sorted(missing)}")
        for name, binding in original["pvcs"].items():
            if name in retired_pvcs:
                continue
            require(
                current["pvcs"].get(name) == binding,
                f"PVC binding or UID changed: {name}",
            )


def baseline_groups():
    return {
        name: items(resource)
        for name, resource in {
            "deployments": "deployments",
            "statefulsets": "statefulsets",
            "daemonsets": "daemonsets",
            "clusters": "clusters.postgresql.cnpg.io",
            "externalsecrets.external-secrets.io": "externalsecrets.external-secrets.io",
            "secretstores.external-secrets.io": "secretstores.external-secrets.io",
            "clustersecretstores.external-secrets.io": "clustersecretstores.external-secrets.io",
            "gateways": "gateways.gateway.networking.k8s.io",
            "routes": "httproutes.gateway.networking.k8s.io",
        }.items()
    }


def capture_baseline(config, baseline_path):
    """Capture recovery identities without rerunning a completed preflight."""
    require(baseline_path, "A baseline destination is required")
    if enabled(config, "node-state"):
        nodes = items("nodes")
        require(
            {obj["metadata"]["name"] for obj in nodes} == set(config["nodes"]),
            "Live node inventory differs from approved inventory",
        )
        require(
            all(ready(obj) and not obj["spec"].get("unschedulable") for obj in nodes),
            "Node readiness or scheduling state changed since preflight",
        )
    pvcs = items("persistentvolumeclaims")
    if enabled(config, "pvc"):
        require(
            all(obj.get("status", {}).get("phase") == "Bound" for obj in pvcs),
            "Unbound PVC",
        )
    inventory_baseline(baseline_groups(), pvcs, baseline_path, "preflight", config=config)
    print("Captured current workload and PVC identities after completed preflight.")


def check_api(config, phase, node, baseline_path):
    print(kube("get", "--raw=/readyz?verbose"))
    if phase != "preflight":
        version = json.loads(kube("version", "-o", "json"))["serverVersion"][
            "gitVersion"
        ]
        require(version == config["target"], "Control plane not at target")
        print(f"API version: {version}")
    print("API readiness verified.")


def check_etcd(config, phase, node, baseline_path):
    etcd_health()


def check_nodes(config, phase, node, baseline_path):
    if phase == "drain":
        obj = json.loads(kube("get", "node", node, "-o", "json"))
        require(obj["spec"].get("unschedulable"), f"{node} must be cordoned")
        print(f"{node}: cordoned")
        return
    nodes = items("nodes")
    require(
        {obj["metadata"]["name"] for obj in nodes} == set(config["nodes"]),
        "Live node inventory differs from approved inventory",
    )
    for obj in nodes:
        name = obj["metadata"]["name"]
        require(ready(obj), f"Node not Ready: {name}")
        require(not obj["spec"].get("unschedulable"), f"Unexpected cordon: {name}")
        for condition in ("MemoryPressure", "DiskPressure", "PIDPressure"):
            require(
                any(
                    c["type"] == condition and c["status"] == "False"
                    for c in obj["status"]["conditions"]
                ),
                f"{name}: {condition} not False",
            )
        version = obj["status"]["nodeInfo"]["kubeletVersion"]
        require(
            version.startswith(config["minor_prefix"]),
            f"Unexpected kubelet version at {name}: {version}",
        )
        if phase == "final" or (phase == "after" and name == node):
            require(version == config["target"], f"{name} is not aligned to target")
        print(f"{name}: Ready, schedulable, no pressure, {version}")


def check_database_policy(config, phase, node, baseline_path):
    check_singletons(config, items("clusters.postgresql.cnpg.io"))
    print(f"Singleton policies verified: {config['singleton_databases']}")


def check_evictions(config, phase, node, baseline_path):
    workers = set(config["workers"] if phase == "preflight" else [node])
    check_eviction_policy(config, workers, items("pods"), items("deployments"),
                          items("statefulsets"), items("clusters.postgresql.cnpg.io"))
    print(f"Eviction policy verified for {sorted(workers)}")


def check_capacity(config, phase, node, baseline_path):
    workers = set(config["workers"] if phase == "preflight" else [node])
    check_request_headroom(items("nodes"), items("pods"), workers)


def check_controllers(config, phase, node, baseline_path):
    deployments = items("deployments")
    statefulsets = items("statefulsets")
    daemonsets = items("daemonsets")
    for obj in deployments + statefulsets:
        desired = obj["spec"].get("replicas", 1)
        require(
            obj.get("status", {}).get("readyReplicas", 0) == desired,
            f"Controller not ready: {identity(obj)}",
        )
        require(
            obj.get("status", {}).get("observedGeneration", 0)
            >= obj["metadata"]["generation"],
            f"Stale controller status: {identity(obj)}",
        )
    for ds in daemonsets:
        state = ds["status"]
        require(
            state.get("numberReady", 0)
            == state.get("desiredNumberScheduled", 0)
            == state.get("updatedNumberScheduled", 0),
            f"DaemonSet incomplete: {identity(ds)}",
        )
    print(f"Ready: {len(deployments)} deployments, {len(statefulsets)} StatefulSets, {len(daemonsets)} DaemonSets")


def check_databases(config, phase, node, baseline_path):
    clusters = items("clusters.postgresql.cnpg.io")
    for obj in clusters:
        require(
            obj.get("status", {}).get("readyInstances", 0) == obj["spec"]["instances"],
            f"CNPG Cluster not ready: {identity(obj)}",
        )
        primary = obj["status"].get("currentPrimary")
        require(primary, f"No CNPG primary: {identity(obj)}")
        result = kube(
            "exec",
            "-n",
            obj["metadata"]["namespace"],
            primary,
            "-c",
            "postgres",
            "--",
            "psql",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-Atq",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "BEGIN; CREATE TEMP TABLE jb_patch_probe(v integer); INSERT INTO jb_patch_probe VALUES (1); SELECT v FROM jb_patch_probe; ROLLBACK;",
        )
        require(result == "1", f"CNPG read/write probe failed: {identity(obj)}")
        print(f"{identity(obj)}: all instances ready; primary {primary} passed read/write probe")


def check_pvcs(config, phase, node, baseline_path):
    pvcs = items("persistentvolumeclaims")
    require(
        all(obj.get("status", {}).get("phase") == "Bound" for obj in pvcs),
        "Unbound PVC",
    )
    print(f"{len(pvcs)} PVCs Bound")


def check_secrets(config, phase, node, baseline_path):
    for resource in (
        "externalsecrets.external-secrets.io",
        "secretstores.external-secrets.io",
        "clustersecretstores.external-secrets.io",
    ):
        objects = items(resource)
        require(
            objects and all(ready(obj) for obj in objects),
            f"{resource} readiness failed",
        )
        print(f"{resource}: {len(objects)} ready")


def gateway_curl_command(config, command):
    """Use normal DNS for legacy service probes targeting Gateway VIPs."""
    if command[0] != "curl":
        return command
    gateway_addresses = set(config.get("legacy_gateway_probe_addresses", []))
    gateway_addresses.update(
        probe["resolve"].split(":", 2)[-1] for probe in config.get("gateway_probes", []) if "resolve" in probe
    )
    result = []
    index = 0
    while index < len(command):
        if (
            command[index] == "--resolve"
            and index + 1 < len(command)
            and command[index + 1].split(":", 2)[-1] in gateway_addresses
        ):
            index += 2
            continue
        result.append(command[index])
        index += 1
    return result


def check_gateways(config, phase, node, baseline_path):
    gateways = items("gateways.gateway.networking.k8s.io")
    routes = items("httproutes.gateway.networking.k8s.io")
    require(
        len(gateways) >= 2 and all(ready(obj, "Programmed") for obj in gateways),
        "Gateway not Programmed",
    )
    for route in routes:
        parents = route.get("status", {}).get("parents", [])
        require(
            parents
            and all(
                all(
                    any(
                        c["type"] == kind and c["status"] == "True"
                        for c in parent["conditions"]
                    )
                    for kind in ("Accepted", "ResolvedRefs")
                )
                for parent in parents
            ),
            f"HTTPRoute not ready: {identity(route)}",
        )
    print(f"{len(gateways)} Gateways programmed; {len(routes)} HTTPRoutes accepted")
    print("Gateway HTTPS probes use normal DNS for Cloudflare-routed access.")
    for probe in config["gateway_probes"]:
        run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--max-time",
                "20",
                probe["url"],
            ]
        )
        print(f"HTTPS probe passed: {probe['url']}")


def check_bgp(config, phase, node, baseline_path):
    peers = [
        peer
        for obj in items("ciliumbgpnodeconfigs.cilium.io")
        for instance in obj.get("status", {}).get("bgpInstances", [])
        for peer in instance.get("peers", [])
    ]
    require(
        len(peers) == int(config["expected_bgp_peers"])
        and all(
            p["peeringState"] == "established"
            and sum(route.get("advertised", 0) for route in p.get("routeCount", [])) > 0
            for p in peers
        ),
        "BGP sessions or advertisements not established",
    )
    print(f"{len(peers)} BGP peers established with advertisements")


def check_metrics(config, phase, node, baseline_path):
    prometheus_path = "/api/v1/namespaces/monitoring/services/http:prometheus-kube-kube-prome-prometheus:9090/proxy/api/v1/query?"
    query = urlencode({"query": 'up{service="prometheus-kube-kube-state-metrics"}'})
    metrics = json.loads(kube("get", "--raw=" + prometheus_path + query))
    series = metrics.get("data", {}).get("result", [])
    require(
        metrics.get("status") == "success"
        and series
        and all(float(item["value"][1]) == 1 for item in series),
        "kube-state-metrics Prometheus scrape not healthy",
    )
    print(f"{len(series)} kube-state-metrics series healthy")


def check_services(config, phase, node, baseline_path):
    for command in config["service_probes"]:
        run(gateway_curl_command(config, command), timeout=120)
    print(f"{len(config['service_probes'])} configured service probes passed")


def check_ceph_health(config, phase, node, baseline_path):
    storage(config)


def check_ceph_stop(config, phase, node, baseline_path):
    for worker in config["workers"] if phase == "preflight" else [node]:
        safe_to_stop(config, worker)


def check_velero(config, phase, node, baseline_path):
    velero(config)


def check_baseline(config, phase, node, baseline_path):
    require(baseline_path or phase == "preflight", "Recovery baseline path required")
    if not baseline_path:
        print("Validation-only preflight: no baseline requested")
        return
    inventory_baseline(baseline_groups(), items("persistentvolumeclaims"), baseline_path, phase, config=config, node=node)
    print(f"Workload and PVC identities {'captured' if phase == 'preflight' else 'verified'}: {baseline_path or 'validation-only (no baseline)'}")


CLUSTER_CHECKS = {
    "api": check_api,
    "etcd": check_etcd,
    "node-state": check_nodes,
    "database-policy": check_database_policy,
    "eviction-policy": check_evictions,
    "capacity": check_capacity,
    "controllers": check_controllers,
    "databases": check_databases,
    "pvc": check_pvcs,
    "external-secrets": check_secrets,
    "gateways": check_gateways,
    "bgp": check_bgp,
    "metrics": check_metrics,
    "service-probes": check_services,
    "ceph-health": check_ceph_health,
    "ceph-safe-to-stop": check_ceph_stop,
    "velero": check_velero,
    "baseline": check_baseline,
}
DRAIN_CHECKS = ("node-state", "eviction-policy", "capacity", "ceph-health", "ceph-safe-to-stop")
PLACEMENT_CHECKS = {"eviction-policy", "capacity", "ceph-safe-to-stop"}


def phase_checks(phase):
    if phase == "drain":
        return DRAIN_CHECKS
    return tuple(
        category for category in CLUSTER_CHECKS
        if phase in {"preflight", "before"} or category not in PLACEMENT_CHECKS
    )


def enabled(config, category):
    return category not in config.get("disabled_checks", [])


def cluster_health(config, phase, node, baseline_path=None, category=None):
    categories = phase_checks(phase)
    require(category is None or category in categories, f"Invalid check for {phase}: {category}")
    for name in (category,) if category else categories:
        if not enabled(config, name):
            print(f"[SKIP] {phase}/{name}: disabled by operator")
            continue
        print(f"[START] {phase}/{name}", flush=True)
        CLUSTER_CHECKS[name](config, phase, node, baseline_path)
        print(f"[PASS] {phase}/{name}", flush=True)


def create_resource(namespace, manifest):
    kube("create", "-n", namespace, "-f", "-", payload=json.dumps(manifest))


def create_pvc(namespace, name, source=None):
    spec = {
        "accessModes": ["ReadWriteOnce"],
        "storageClassName": "rook-ceph-block",
        "resources": {"requests": {"storage": "1Gi"}},
    }
    if source:
        spec["dataSource"] = {
            "name": source,
            "kind": "VolumeSnapshot",
            "apiGroup": "snapshot.storage.k8s.io",
        }
    create_resource(
        namespace,
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": name},
            "spec": spec,
        },
    )


def marker_pod(namespace, node, name, claim, command):
    create_resource(
        namespace,
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name},
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {"kubernetes.io/hostname": node},
                "containers": [
                    {
                        "name": "probe",
                        "image": CANARY_IMAGE,
                        "command": ["sh", "-ec", command],
                        "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                    }
                ],
                "volumes": [
                    {"name": "data", "persistentVolumeClaim": {"claimName": claim}}
                ],
            },
        },
    )
    kube(
        "wait",
        "-n",
        namespace,
        "--for=jsonpath={.status.phase}=Succeeded",
        f"pod/{name}",
        "--timeout=15m",
        timeout=940,
    )
    kube(
        "delete",
        "pod",
        name,
        "-n",
        namespace,
        "--wait=true",
        "--timeout=5m",
        timeout=330,
    )


def delete_canary(namespace):
    kube("delete", "namespace", namespace, "--wait=true", "--timeout=10m", timeout=630)


def canary(node):
    """Provision and snapshot a fresh RBD PVC, remount the restored marker on the tested worker."""
    namespace = f"k8s-patch-canary-{uuid.uuid4().hex[:12]}"
    kube("create", "namespace", namespace)
    marker = uuid.uuid4().hex
    try:
        create_pvc(namespace, "source")
        marker_pod(
            namespace,
            node,
            "writer",
            "source",
            f"printf %s {marker} > /data/marker; sync; nslookup kubernetes.default.svc.cluster.local",
        )
        marker_pod(
            namespace,
            node,
            "remount",
            "source",
            f'test "$(cat /data/marker)" = {marker}',
        )
        create_resource(
            namespace,
            {
                "apiVersion": "snapshot.storage.k8s.io/v1",
                "kind": "VolumeSnapshot",
                "metadata": {"name": "snapshot"},
                "spec": {
                    "volumeSnapshotClassName": "csi-rbdplugin-snapclass",
                    "source": {"persistentVolumeClaimName": "source"},
                },
            },
        )
        kube(
            "wait",
            "-n",
            namespace,
            "--for=jsonpath={.status.readyToUse}=true",
            "volumesnapshot/snapshot",
            "--timeout=15m",
            timeout=940,
        )
        create_pvc(namespace, "restored", "snapshot")
        marker_pod(
            namespace,
            node,
            "reader",
            "restored",
            f'test "$(cat /data/marker)" = {marker}',
        )
    except Exception:
        print(
            f"Preserved failed canary namespace {namespace} for diagnosis.",
            file=sys.stderr,
        )
        raise
    delete_canary(namespace)
    print(f"RBD provision, remount, DNS and snapshot recovery passed on {node}.")


def wait_velero(resource, name, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        obj = json.loads(kube("get", resource, name, "-n", "velero", "-o", "json"))
        status = obj.get("status", {})
        phase = status.get("phase", "New")
        if phase == "Completed":
            require(
                status.get("errors", 0) == 0, f"{resource}/{name} completed with errors"
            )
            return
        require(
            "Failed" not in phase and phase != "Deleting",
            f"{resource}/{name} reached {phase}",
        )
        time.sleep(20)
    raise GateError(f"{resource}/{name} did not finish before the approved timeout")


def final_recovery(config):
    """Run the configured full backup schedule and restore a known RBD marker in an isolated namespace."""
    if enabled(config, "velero"):
        velero(config)
    suffix = uuid.uuid4().hex[:10]
    source = f"k8s-patch-source-{suffix}"
    destination = f"k8s-patch-restored-{suffix}"
    backup_name = f"{config['backup_schedule']}-k8s-patch-{suffix}"
    restore_name = f"k8s-patch-restore-{suffix}"
    kube("create", "namespace", source)
    marker = uuid.uuid4().hex
    try:
        create_pvc(source, "source")
        marker_pod(
            source,
            config["canary_workers"][0],
            "writer",
            "source",
            f"printf %s {marker} > /data/marker; sync",
        )
        original_pv = kube(
            "get", "pvc", "source", "-n", source, "-o", "jsonpath={.spec.volumeName}"
        )
        schedule = json.loads(
            kube(
                "get",
                "schedule.velero.io",
                config["backup_schedule"],
                "-n",
                "velero",
                "-o",
                "json",
            )
        )
        spec = schedule["spec"]["template"]
        require(
            "*" in spec.get("includedNamespaces", [])
            and source not in spec.get("excludedNamespaces", []),
            "Full backup schedule excludes the recovery canary",
        )
        require(
            spec.get("snapshotMoveData") is True,
            "Scheduled backup does not enable CSI data movement",
        )
        create_resource(
            "velero",
            {
                "apiVersion": "velero.io/v1",
                "kind": "Backup",
                "metadata": {
                    "name": backup_name,
                    "labels": {"velero.io/schedule-name": config["backup_schedule"]},
                },
                "spec": spec,
            },
        )
        wait_velero(
            "backup.velero.io", backup_name, int(config["backup_timeout_seconds"])
        )
        create_resource(
            "velero",
            {
                "apiVersion": "velero.io/v1",
                "kind": "Restore",
                "metadata": {"name": restore_name},
                "spec": {
                    "backupName": backup_name,
                    "includedNamespaces": [source],
                    "namespaceMapping": {source: destination},
                    "restorePVs": True,
                },
            },
        )
        wait_velero(
            "restore.velero.io", restore_name, int(config["backup_timeout_seconds"])
        )
        marker_pod(
            destination,
            config["canary_workers"][1],
            "reader",
            "source",
            f'test "$(cat /data/marker)" = {marker}',
        )
        restored_pv = kube(
            "get",
            "pvc",
            "source",
            "-n",
            destination,
            "-o",
            "jsonpath={.spec.volumeName}",
        )
        require(
            original_pv and restored_pv and original_pv != restored_pv,
            "Velero did not restore to a distinct PVC/PV",
        )
    except Exception:
        print(
            f"Preserved backup/restore records {backup_name}, {restore_name} and canary namespaces {source}, {destination}",
            file=sys.stderr,
        )
        raise
    delete_canary(destination)
    delete_canary(source)
    print(
        f"Full backup {backup_name} and isolated cross-architecture data restore {restore_name} completed."
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "phase",
        choices=[
            "preflight",
            "capture",
            "before",
            "drain",
            "after",
            "final",
            "backup",
            "canary",
            "final-recovery",
            "placement",
        ],
    )
    parser.add_argument("--config", default="{}", type=json.loads)
    parser.add_argument("--check-category", choices=CLUSTER_CHECKS)
    parser.add_argument("--node")
    parser.add_argument("--directory")
    parser.add_argument("--baseline")
    args = parser.parse_args()
    if args.phase == "capture":
        capture_baseline(args.config, args.baseline)
    elif args.phase == "backup":
        backup(args.directory, args.config)
    elif args.phase == "canary":
        canary(args.node)
    elif args.phase == "final-recovery":
        final_recovery(args.config)
    elif args.phase == "placement":
        fleet_placement(args.config)
    else:
        deadline = time.monotonic() + (600 if args.phase in {"after", "final"} else 0)
        while True:
            try:
                cluster_health(args.config, args.phase, args.node, args.baseline, args.check_category)
                break
            except GateError as error:
                if time.monotonic() >= deadline:
                    raise
                print(f"Waiting for recovery: {error}", flush=True)
                time.sleep(15)


if __name__ == "__main__":
    try:
        main()
    except (
        GateError,
        subprocess.TimeoutExpired,
        OSError,
        KeyError,
        ValueError,
    ) as error:
        sys.exit(f"Kubernetes patch validation stopped: {error}")
