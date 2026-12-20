# Ubuntu 26.04.1 LTS and Raspberry Pi EEPROM maintenance

Issues [#387](https://github.com/jhbutler-net/BareMetalK8s/issues/387) and [#389](https://github.com/jhbutler-net/BareMetalK8s/issues/389). Joel executes approved host and cluster operations. The BareMetalK8s TinyDev maintenance task records the cross-repository scope. Keep #385 and its final acceptance with the designated Kubernetes patch session.

## Scope and sequence

The Raspberry Pi EEPROM workflow is independent of the operating-system upgrade. `cluster.yaml` remains the joined inventory. Pi workers 1–5 are candidates; `pi-masters` is currently empty. The spare 192.168.88.209 is unjoined and uses a one-host inline inventory. The guard rejects a joined host lacking worker membership and excludes the single control plane. Inspect additional standalone Pi hosts individually using their actual address and model. Pi 4/400/CM4 and Pi 5/500/CM5 have EEPROMs. Earlier models require their own boot-firmware procedure.

Rehearse on the spare first. Once the spare succeeds, #385 is accepted and the ESO/KSM review is accepted or explicitly deferred, choose an ARM64 joined pilot (worker2 subject to placement) and an AMD64 pilot (every AMD64 worker has an OSD). Re-evaluate placement before each stage. After both pilots are accepted, perform the remaining workers individually, then the control plane in a separately reviewed outage. No concurrent node, firmware, Ceph or other disruptive maintenance.

## Owner prerequisites for every operation

- Review the exact source commit, target and action. Record the approval reference, maintenance window, recovery path, package/source baseline and accepted workload downtime in the linked issue. `jb_maintenance_approval` points to that record; a populated variable does not grant permission.
- Confirm SSH, passwordless/become access as appropriate and physical or remote console, recoverable boot media, stable power, off-host backups and restoration procedure. For Pis capture bootloader configuration (`sudo rpi-eeprom-config`) and the known-good boot medium. Keep model-specific recovery media. Confirm enough free root, `/var`, boot and firmware partition space and inodes. The release playbook requires 15 GiB on `/` as a rehearsal threshold, subject to the upgrader's own space checks.
- For workers, review fresh API, etcd, workload placements, controllers, PDBs, persistent and temporary data, backup and restore evidence, spare capacity, actual Ceph monitor quorum, OSD safe-to-stop, active+clean PGs and current warning acceptance. For each affected workload choose sufficient replicas or accepted downtime. Preserve PVCs. Confirm no backup/restore is in flight. Accept temporary data loss only for the reviewed workloads.
- Verify management and admin context and target UID. Owner cordons and drains using ordinary Eviction API, after reviewing `emptyDir` contents. No force, eviction bypass or PVC deletion. The playbook's worker guard asserts cordon and checks remaining active pods are DaemonSets. Leave the worker cordoned through host and infrastructure verification.

Example worker drain, executed from the verified admin context after the above approvals:

```sh
kubectl config current-context
kubectl get node k8s-worker2 -o wide
kubectl get pods -A --field-selector spec.nodeName=k8s-worker2 -o wide
kubectl get pdb -A
kubectl cordon k8s-worker2
kubectl drain k8s-worker2 --ignore-daemonsets --timeout=30m
```

Add `--delete-emptydir-data` only if loss has been accepted for all affected workloads. If drain fails, stop and resolve the cause with the owning workload (including database availability policy). Review normal service/data recovery before retry or uncordon.

## EEPROM rehearsal and worker stages

The firmware inspection reads `rpi-eeprom-update` from the Ubuntu package, checks the actual model and parses the current/candidate Unix timestamps. Stable/default channel only. Verify the package candidate from the stable Ubuntu repositories (`apt-cache policy rpi-eeprom`) and install the reviewed package version if missing or stale while the node is in its approved maintenance window. The updater can return 1 when an update is available. Pi 4 family requires 2022-11-25 or newer, Pi 5 family requires 2025-02-11 or newer. An unexpected output format, frozen EEPROM, newer-than-channel installed firmware or unsupported model needs review.

Spare inspection (from the Ansible repository, following review):

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/update-pi-eeprom.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209
```

Review the `LATEST` timestamp and `RELEASE` line. Example invocation after entering the actual approved timestamp and issue approval URL into shell variables `jb_eeprom_timestamp` and `jb_approval_url`:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/update-pi-eeprom.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209 \
  -e jb_maintenance_mode=apply -e "jb_eeprom_expected=$jb_eeprom_timestamp" \
  -e "jb_maintenance_approval=$jb_approval_url"
```

The workflow stages `rpi-eeprom-update -a` only if the reviewed update is available, reboots and checks the installed timestamp and updater status. For a joined worker replace the inline inventory with `-i cluster.yaml` and both host references with the chosen worker. Before `apply`, follow the worker prerequisites and drain. For rechecking a recovered host, use `jb_maintenance_mode=verify` with the expected timestamp. Record current/latest, release channel, model, bootloader configuration, boot/SSH, storage mounts and runtime state. The playbook checks worker services and Ready. The owner checks the complete workload/storage/network recovery below before uncordon and next host.

If firmware staging or reboot fails, preserve the failure output and stop. Inspect console/boot diagnostics. Use the model-specific [Raspberry Pi bootloader recovery](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html) with a recovery SD card (or CM recovery procedure where applicable) to install reviewed stable firmware and restore the saved boot configuration. Keep the original disk and backups intact. Reverify boot, SSH and actual firmware before retry with fresh approval. See [Canonical's EEPROM minimums](https://ubuntu.com/hardware/docs/boards/how-to/ubuntu_supported/raspberry-pi/).

## Spare release rehearsal and package alignment

Read-only spare baseline on 20 December: Ubuntu 24.04.4, 6.8.0-1068-raspi, 22 GiB root and 317 MiB boot firmware available, standard 26.04.1 LTS offer, kubeadm/kubelet/kubectl 1.36.0-1.1 and containerd.io 2.2.3; no holds. Pi 4B Rev 1.2 EEPROM current and latest timestamp `1767975133` (2026-01-09), default channel, VL805 up to date. No EEPROM flash is needed at this baseline. The exact four-package simulation for Kubernetes 1.36.8 and containerd `2.4.2-4~ubuntu.24.04~noble` completed without removals. Existing containerd config dumps as version 3 with obsolete entries and systemd cgroups enabled; review the v4 conversion before OS apply. The Noble stable update simulation still lists pending updates. Refresh on host. Verify no `/etc/kubernetes/kubelet.conf`, control-plane manifests, cluster credentials or running CRI workloads. Do not join the spare. Confirm boot media backup or reimage acceptance.

Before applying, reconcile signed sources. The Kubernetes minor source must remain `https://pkgs.k8s.io/core:/stable:/v1.36/deb/`, Docker `https://download.docker.com/linux/ubuntu noble stable` with its existing keyring, and Ubuntu Noble stable including updates/security. Preserve the existing signing keys. Both architecture indexes offered 2.4.2-1 through 2.4.2-4 Noble builds at review. The spare uses the reviewed `2.4.2-4~ubuntu.24.04~noble` build. Its unjoined-host preparation is separate from joined-node maintenance; do not use the preparation playbook on a joined node.

The preparation workflow defaults to read-only inspection. It checks identity, firmware, space, the normal LTS offer, stable APT origin, exact package availability and simulated package alignment. Run from the reviewed Ansible checkout:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/prepare-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209
```

Review the simulated package change and recovery plan, then Joel records the exact source and operation approval in the linked handoff. Run after setting `jb_approval_url` to that approval record:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/prepare-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209 \
  -e jb_maintenance_mode=apply -e "jb_maintenance_approval=$jb_approval_url"
```

This installs the exact Kubernetes and containerd builds, holds all four packages, applies the existing repository containerd v4 template with a backup of the previous configuration, restarts containerd when necessary, simulates and applies remaining stable Noble updates without package removals, and reboots when required. It verifies the actual versions and holds, v4/systemd cgroup config, containerd service and absence of pending stable updates. Capture the reported `jb_containerd_config_sha256` and set `jb_config_sha256` to that value. Set `jb_noble_containerd_version=2.4.2-4~ubuntu.24.04~noble` for the next stage. On any failure, stop and inspect the result; package holds are reestablished even if alignment fails. Restore the saved containerd config or media under the reviewed recovery procedure if needed.

For joined hosts preserve the already installed Kubernetes 1.36.8 pins and 2.4.2 Noble containerd build, and review the host-specific runtime configuration. If mismatched, stop and separately review alignment. Temporarily hold containerd for the OS transition after recording its previous hold state. Complete pending approved stable updates while drained. Do not import the unjoined preparation playbook into a worker rollout.

## Ubuntu release upgrade

Inspect one target with no changes to the release or packages:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/upgrade-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209
```

Owner approves exact source, `jb_noble_containerd_version`, configuration checksum, recovery and target. Ensure Prompt=lts in `/etc/update-manager/release-upgrades`, stable sources, sufficient space and no pending stable update transaction. Apply on the spare:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/upgrade-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209 \
  -e jb_maintenance_mode=apply -e "jb_maintenance_approval=$jb_approval_url" \
  -e "jb_containerd_package=$jb_noble_containerd_version" \
  -e "jb_containerd_config_sha256=$jb_config_sha256"
```

The Noble release upgrader checks APT candidates even for held packages. A normal `apt-get -s dist-upgrade` can report zero changes while a held package still has a newer candidate. The playbook simulates the exact approved Kubernetes and containerd preferences without modifying the real APT configuration, then requires that the installed versions will be selected and no non-phased upgrade candidates remain. During approved apply it installs a temporary dedicated preference file (`/etc/apt/preferences.d/99-tinydev-release-pins.pref`) with priority 999 for the four exact installed versions, verifies real candidates with the upgrader-equivalent Python APT check, invokes the normal upgrader and removes the dedicated preference file on success or task failure before reboot. Package holds remain in place. If a connection failure prevents cleanup, inspect the dedicated file and remove it only after reviewing the stopped stage and before reconciling Resolute sources. The normal noninteractive LTS upgrader runs with a four-hour timeout and reboots. On a Raspberry Pi, the playbook requires `piboot-try --test` to show new staged boot assets and uses `piboot-try --reboot` for the A/B activation, then waits for promotion and checks the actual running kernel and current boot state. If a previously upgraded Pi still runs its old kernel with untested boot assets, Joel can activate the staged assets with `uv run ansible -i 192.168.88.209, 192.168.88.209 -b -m ansible.builtin.reboot -a 'reboot_command="piboot-try --reboot" reboot_timeout=1800'` after confirming the package manager is idle, the new state is `unknown`, and the recovery console is available. Do not force a retry of a failed (`bad`) boot asset without investigating it. See [Canonical Pi A/B boot guidance](https://ubuntu.com/hardware/docs/boards/explanations/piboot-ab/). Retain console access. Failure or lost SSH requires inspection of `/var/log/dist-upgrade`, `dpkg --audit`, boot logs and console before any retry. If the spare cannot be recovered, reimage or restore the saved media. For joined nodes keep the failed host isolated and cordoned, restore the reviewed recoverable host configuration and storage identity or follow the approved reprovisioning path. Avoid running another `do-release-upgrade` if the release has already changed.

After reboot, the unjoined reconciliation workflow checks the running Resolute kernel (including Pi A/B promotion), the Kubernetes pins and holds, existing signing keys, the reviewed config checksum, and any leftover dedicated Noble preference. It reports and restores the reviewed source definitions in DEB822 format, preserving the upgrader's disabled original source files. It refuses competing source definitions and unrelated changes. Review the plan with:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/reconcile-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209
```

With review of the exact source, existing signing keys, containerd config checksum and approved host operation recorded, execute:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/reconcile-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209 \
  -e jb_maintenance_mode=apply -e "jb_maintenance_approval=$jb_approval_url" \
  -e "jb_containerd_config_sha256=$jb_config_sha256"
```

This reestablishes Docker Resolute and Kubernetes 1.36 signed sources using the reviewed existing keyrings, removes only the verified temporary Noble preference if left over, refreshes indexes, and verifies exact package origins. It simulates the transaction and refuses package removals or other package installation. The exact Resolute containerd build can have a smaller Debian revision than the Noble build despite the same upstream version; the playbook explicitly allows that one reviewed package transition, reholds containerd even if installation fails, and verifies that Kubernetes versions/holds, the runtime configuration, service and dpkg state remain correct. Override `jb_kubernetes_keyring` or `jb_docker_keyring` only after reviewing the actual existing signing keys, and use this playbook only on the unjoined spare. Joined nodes require separate reviewed post-upgrade source and runtime reconciliation, including preserving the gVisor repository on enabled workers.

Record successful package, runtime and config readback. If the upgrade modified the reviewed config, inspect the diff and recover or explicitly approve the new configuration checksum before verification. Use the same inventory and host arguments as the apply stage:

```sh
uv run ansible-playbook -i 192.168.88.209, playbooks/upgrade-ubuntu-release.yaml \
  --limit 192.168.88.209 -e jb_maintenance_host=192.168.88.209 \
  -e jb_maintenance_mode=verify \
  -e 'jb_containerd_package=2.4.2-1~ubuntu.26.04~resolute' \
  -e "jb_containerd_config_sha256=$jb_config_sha256"
```

Verify mode checks the kernel, exact package versions, holds, package availability, config and runtime; on a worker also Ready, Kubernetes patch and cordon. Confirm host reboot, SSH, time, interfaces/routes, mounts, system logs and `dpkg --audit`. Retain the containerd hold until Joel explicitly reviews future runtime upgrade policy. The spare is accepted only after owner readback; ARM64 joined and AMD64 rehearsal remain distinct. Ubuntu guidance: [release upgrade](https://documentation.ubuntu.com/server/how-to/software/upgrade-your-release/).

## Joined workloads and control plane

Use `cluster.yaml` and limit to one current worker. All host checks above apply and the owner must perform availability prerequisites for every stage. After verified host boot, confirm API readiness and fresh node Lease, Cilium agents and health before uncordon. Verify Ceph quorum, OSD up/in and all PGs active+clean, no new warnings, CSI controller/node readiness, DNS, service connectivity and BGP peers/Gateway traffic. Joel checks the node's gVisor runtime if labelled enabled using an explicitly targeted smoke workload, then an RBD disposable PVC provision/attach/write/read/remount and snapshot recovery on both pilot architectures. Where scheduling is required, owner authorizes uncordon after host and infrastructure gates, then verifies actual workloads, consumer/data recovery and backup. Stop and isolate if any check fails. Re-evaluate availability, including singleton databases, Prometheus temporary data and pod placements before each next worker. Refer to the existing [Kubernetes patch runbook](kubernetes-1.36-patch-alignment.md) for detailed baseline commands and recovery gates, using fresh stage-specific decisions and no temporary patch exceptions.

The control plane is deliberately excluded from the worker playbooks. Prepare its dedicated owner procedure after both pilots: fresh verified off-host etcd snapshot and restore check, kubeadm/static manifests, custom issuer/audiences, disabled kube-proxy, PKI and config backups; confirm recovery console and explicit API outage. Use the same reviewed stable release and exact package/hold policy, perform normal LTS upgrade and reboot from console, align package sources/containerd, then confirm etcd, API readyz, static pods, auth, DNS, Kubernetes patch, workload/network/storage recovery and fresh backup before closing fleet acceptance. Do not use the worker drain workflow for this single control plane.
