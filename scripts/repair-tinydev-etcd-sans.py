#!/usr/bin/env python3
"""Repair the migrated TinyDev etcd server/peer SANs without changing etcd data."""

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

NODE = "k8s-master-amd"
ADDRESS = "192.168.88.200"
ENDPOINT = f"https://{ADDRESS}:2379"
LOOPBACK = "https://127.0.0.1:2379"
PKI = Path("/etc/kubernetes/pki/etcd")
MANIFEST = Path("/etc/kubernetes/manifests/etcd.yaml")
KUBE = ["kubectl", "--kubeconfig=/etc/kubernetes/admin.conf", "--request-timeout=10s"]
CRI = ["crictl", "--runtime-endpoint", "unix:///run/containerd/containerd.sock"]
FILES = ("server.crt", "server.key", "peer.crt", "peer.key")


def run(*args, timeout=15):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr.strip()[:800]}")
    return result.stdout.strip()


def etcd_ids():
    return run(*CRI, "ps", "--label", "io.kubernetes.container.name=etcd", "-q").splitlines()


def etcd(endpoint, *args):
    ids = etcd_ids()
    if len(ids) != 1:
        raise RuntimeError(f"Expected one running etcd container, found {len(ids)}")
    return run(
        *CRI, "exec", ids[0], "etcdctl", f"--endpoints={endpoint}",
        f"--cacert={PKI}/ca.crt", f"--cert={PKI}/healthcheck-client.crt",
        f"--key={PKI}/healthcheck-client.key", "--dial-timeout=3s",
        "--command-timeout=5s", *args,
    )


def check_member():
    print(etcd(LOOPBACK, "endpoint", "health"), flush=True)
    members = json.loads(etcd(LOOPBACK, "member", "list", "-w", "json"))["members"]
    if len(members) != 1:
        raise RuntimeError("Expected a single etcd member")
    member = members[0]
    if (member["name"] != NODE or member["peerURLs"] != [f"https://{ADDRESS}:2380"]
            or member["clientURLs"] != [ENDPOINT]):
        raise RuntimeError(f"Unexpected member addresses: {member['name']} {member['peerURLs']} {member['clientURLs']}")
    if etcd(LOOPBACK, "alarm", "list"):
        raise RuntimeError("Etcd has active alarms")


def verify_san(directory, cert, address):
    run("openssl", "verify", "-CAfile", str(PKI / "ca.crt"), "-purpose", "sslserver",
        "-verify_ip", address, str(directory / cert))


def wait_stopped():
    for _ in range(60):
        if not etcd_ids():
            return
        time.sleep(2)
    raise RuntimeError("Etcd container did not stop after removing the static manifest")


def wait_healthy(endpoint):
    last = None
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            print(etcd(endpoint, "endpoint", "health"), flush=True)
            check_member()
            print(run(*KUBE, "get", "--raw=/readyz"), flush=True)
            return
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            last = error
            time.sleep(5)
    raise RuntimeError(f"Etcd/API did not recover: {last}")


def install_pairs(source):
    for filename in FILES:
        temporary = PKI / f".{filename}.san-repair"
        shutil.copy2(source / filename, temporary)
        os.replace(temporary, PKI / filename)


def restore_manifest(saved):
    temporary = MANIFEST.parent.parent / ".etcd-san-repair.yaml"
    shutil.copy2(saved, temporary)
    os.replace(temporary, MANIFEST)


def activate(source, originals, saved_manifest):
    """Stop etcd before replacing a key/certificate pair; always restore the manifest."""
    MANIFEST.unlink()
    try:
        wait_stopped()
        try:
            install_pairs(source)
        except Exception:
            install_pairs(originals)
            raise
    finally:
        restore_manifest(saved_manifest)


def prepare(work, version):
    original = work / "original"
    original.mkdir(mode=0o700)
    for filename in FILES:
        shutil.copy2(PKI / filename, original / filename)
    saved_manifest = work / "etcd.yaml"
    shutil.copy2(MANIFEST, saved_manifest)
    stage = work / "pki"
    staged_etcd = stage / "etcd"
    staged_etcd.mkdir(mode=0o700, parents=True)
    shutil.copy2(PKI / "ca.crt", staged_etcd / "ca.crt")
    shutil.copy2(PKI / "ca.key", staged_etcd / "ca.key")
    config = work / "kubeadm.yaml"
    config.write_text(f"""apiVersion: kubeadm.k8s.io/v1beta4
kind: InitConfiguration
localAPIEndpoint:
  advertiseAddress: {ADDRESS}
  bindPort: 6443
nodeRegistration:
  name: {NODE}
---
apiVersion: kubeadm.k8s.io/v1beta4
kind: ClusterConfiguration
kubernetesVersion: {version}
certificatesDir: {stage}
etcd:
  local:
    dataDir: /var/lib/etcd
""")
    try:
        for phase in ("etcd-server", "etcd-peer"):
            print(run("kubeadm", "init", "phase", "certs", phase, "--config", str(config), timeout=120), flush=True)
    finally:
        (staged_etcd / "ca.key").unlink(missing_ok=True)
    for cert in ("server.crt", "peer.crt"):
        for ip in (ADDRESS, "127.0.0.1"):
            verify_san(staged_etcd, cert, ip)
        print(run("openssl", "x509", "-in", str(staged_etcd / cert), "-noout", "-ext", "subjectAltName"), flush=True)
    run("openssl", "verify", "-CAfile", str(PKI / "ca.crt"), "-purpose", "sslclient", str(staged_etcd / "peer.crt"))
    return original, staged_etcd, saved_manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Apply the reviewed SAN repair and restart etcd")
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split(".")[0] != NODE:
        raise RuntimeError(f"Run as root on {NODE} only")
    if not MANIFEST.is_file() or not (PKI / "ca.key").is_file():
        raise RuntimeError("Expected static etcd manifest and existing CA key")
    if json.loads(run(*KUBE, "version", "-o", "json"))["serverVersion"]["gitVersion"] != "v1.36.0":
        raise RuntimeError("Unexpected API version; this repair is scoped to the stopped 1.36.0 upgrade")
    version = run("kubeadm", "version", "-o", "short")
    if version != "v1.36.8":
        raise RuntimeError(f"Unexpected kubeadm version: {version}")
    check_member()
    print(run(*KUBE, "get", "--raw=/readyz"), flush=True)
    for cert in ("server.crt", "peer.crt"):
        print(run("openssl", "x509", "-in", str(PKI / cert), "-noout", "-ext", "subjectAltName"), flush=True)
    if not args.apply:
        print(f"Plan: sign only etcd server and peer with existing CA for {ADDRESS}, restart etcd and verify both endpoints.")
        return
    os.umask(0o077)
    work = Path(tempfile.mkdtemp(prefix="tinydev-etcd-san-", dir="/var/backups"))
    original, staged, saved_manifest = prepare(work, version)
    print(f"Staged and verified certificates; originals saved at {original}", flush=True)
    activate(staged, original, saved_manifest)
    try:
        wait_healthy(ENDPOINT)
    except Exception as error:
        print(f"New certificates did not recover. Restoring original pair: {error}", flush=True)
        activate(original, original, saved_manifest)
        wait_healthy(LOOPBACK)
        raise RuntimeError(f"Original loopback/API service recovered; repair unsuccessful. Artifacts: {work}") from error
    print(f"Etcd endpoint SAN repair successful. Original certificates and manifest retained at {work}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, KeyError) as error:
        raise SystemExit(f"Etcd SAN repair stopped: {error}")
