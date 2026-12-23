# Ubuntu 26.04.1 LTS and Raspberry Pi EEPROM maintenance

Issues [#387](https://github.com/jhbutler-net/BareMetalK8s/issues/387) and [#389](https://github.com/jhbutler-net/BareMetalK8s/issues/389). Joel executes approved host and cluster operations. The BareMetalK8s TinyDev maintenance task records the cross-repository scope. Keep #385 and its final acceptance with the designated Kubernetes patch session.

## Scope and sequence

The Raspberry Pi EEPROM workflow is independent of the operating-system upgrade. `cluster.yaml` remains the joined inventory. Pi workers 1–5 are candidates; `pi-masters` is currently empty. The spare 192.168.88.209 is unjoined and uses a one-host inline inventory. The guard rejects a joined host lacking worker membership and excludes the single control plane. Inspect additional standalone Pi hosts individually using their actual address and model. Pi 4/400/CM4 and Pi 5/500/CM5 have EEPROMs. Earlier models require their own boot-firmware procedure.

Rehearse on the spare first. Once the spare succeeds, #385 is accepted and the ESO/KSM review is accepted or explicitly deferred, resolve the root-capacity and stable-source blockers below, then choose an ARM64 joined pilot (worker4 is a low-disruption candidate subject to #385 and fresh recovery evidence) and an AMD64 pilot (every AMD64 worker has an OSD). Re-evaluate placement before each stage. After both pilots are accepted, perform the remaining workers individually, then the control plane in a separately reviewed outage. No concurrent node, firmware, Ceph or other disruptive maintenance.

## Owner prerequisites for every operation

- Review the exact source commit, target and action. Record the approval reference, maintenance window, recovery path, package/source baseline and accepted workload downtime in the linked issue. `jb_maintenance_approval` points to that record; a populated variable does not grant permission.
- Confirm SSH, passwordless/become access as appropriate and physical or remote console, recoverable boot media, stable power, off-host backups and restoration procedure. For Pis capture bootloader configuration (`sudo rpi-eeprom-config`) and the known-good boot medium. Keep model-specific recovery media. Confirm enough free root, `/var`, boot and firmware partition space and inodes. The release playbook requires 15 GiB on `/` as a rehearsal threshold, subject to the upgrader's own space checks.
- For approval-based SSH agents, approve the application running Ansible and choose a bounded approval window of 2–8 hours according to the expected workflow duration. Use the shortest available window that covers the planned maintenance. In 1Password 8.12.50 or later, open Settings > Developer > SSH key approval frequency and choose **Once for each app**. Use the 8-hour approval for ordinary windows, or the 24-hour approval for the multi-node fleet rollout. Approve the key from the actual terminal application running Ansible. A timed approval survives 1Password locking, but signing still requires the app to be unlocked. Review Security auto-lock settings and keep the controller available to unlock when needed. For an unattended workflow beyond the interactive agent window, use a separately approved temporary maintenance credential with a bounded lifetime and explicit revocation. See [1Password SSH authorization settings](https://developer.1password.com/docs/ssh/agent/authorization/).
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

## Joined-node preflight cleanup and stable-source blockers

The joined-node audits are read-only and report package versions and holds, candidates, active source definitions, firmware, runtime configuration, services, disk and boot capacity, and the normal LTS offer. Use the two Ansible entrypoints with `cluster.yaml`:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/inspect-ubuntu-rollout.yaml --limit masters:workers
uv run ansible-playbook -i cluster.yaml playbooks/inspect-ubuntu-rollout-capacity.yaml --limit workers
```

The 20–21 December audit found that both worker1 (5.86 GiB free) and worker2 (9.62 GiB free) are below the 15 GiB root preflight floor, and all nine joined hosts use the repository-owned Noble proposed policy. Track these through [#409](https://github.com/jhbutler-net/BareMetalK8s/issues/409), [#410](https://github.com/jhbutler-net/BareMetalK8s/issues/410), and [#411](https://github.com/jhbutler-net/BareMetalK8s/issues/411). The root and containerd directories share the same filesystem on both workers. Cleanup may be insufficient; the final measured free space determines whether storage expansion remains necessary.

The cleanup playbook defaults to inspection and reports root and runtime filesystem bytes, the deficit, APT download cache, archived journal usage, exact rotated file candidates, eligible bytes and open handles, and, when the root target is at risk, runtime object counts, existing kubelet checksum, recovery copy status and temporary GC thresholds. It also saves a concise JSON report on the operator's machine under `~/.local/state/ansible-k8s/ubuntu-cleanup/<worker>/` (override with an absolute `jb_cleanup_report_root`). Each run has its own private `report.json` and updates `latest-inspect.json`, `latest-apply.json` or `latest-recovery.json`, including the phase, capacity, original baseline, kubelet checksums, recovery results and any failed task. The playbook prints the report path at the start and finish. Checkpoints are saved before the drain and again before GC modifies the kubelet configuration, so an interruption leaves the preserved recovery evidence. Share the latest JSON report for triage without retrieving individual tasks from terminal output.

Use the checked-in worker-specific scope files:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker1 -e @playbooks/vars/ubuntu-cleanup-worker1.yaml
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker2 -e @playbooks/vars/ubuntu-cleanup-worker2.yaml
```

Joel approved downloadable APT archive cleanup, archived journals and conventional rotated file logs older than seven days, and unused runtime objects. Online cleanup is idempotent and does not require a drain. It rechecks the age, regular-file type and open handles immediately before removing any candidate archive. It preserves active/open logs, current and fallback kernels, kubelet-managed pod logs, running containers, referenced and pinned images, and persistent data. The journals are rotated before vacuuming archived records. Review the exact source and record the operation approval in the corresponding issue, then run each worker individually (stop on an unexpected failure):

```sh
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker1 -e @playbooks/vars/ubuntu-cleanup-worker1.yaml \
  -e jb_cleanup_mode=apply -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/409
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker2 -e @playbooks/vars/ubuntu-cleanup-worker2.yaml \
  -e jb_cleanup_mode=apply -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/410
```

If online cleanup meets the free-space threshold, the playbook completes without workload interruption. If it falls short, the output gives the actual reclaimed and remaining bytes. The playbook stops unless Joel also supplied the reviewed runtime-maintenance approval. Do not advance to a release upgrade until both capacity blockers and the stable-source blocker are verified.

For the additional native GC stage, Joel accepted planned interruption of MariaDB, cert-manager cainjector and webhook on worker1, and Velero on worker2 only with the idle backup/restore gate. The worker2 approval permits the disposable `plugins` and `scratch` emptyDirs; persistent data and PVC bindings must be preserved. The scope files set these specific decisions and existing Ceph warnings. A newly placed singleton, unreviewed temporary volume, PDB, active backup/restore or unhealthy service remains a blocker. The scope references the restore candidate `k8s-patch-restore-4a58baa4cc` from #385; the live gate requires a completed, error-free record and a fresh successful backup. If a different verified restore is accepted, set `jb_cleanup_verified_restore` to that exact record. The designated session must complete #385 acceptance, including the removal of its temporary disk-warning exception, before the disruptive cleanup. Record fresh recovery, context, downtime and exact source approval in the corresponding issue, then include `jb_cleanup_gc_approval` for each selected worker. For example, after the respective approval is recorded:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker1 -e @playbooks/vars/ubuntu-cleanup-worker1.yaml \
  -e jb_cleanup_mode=apply -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/409 \
  -e jb_cleanup_gc_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/409
uv run ansible-playbook -i cluster.yaml playbooks/cleanup-ubuntu-worker.yaml \
  --limit k8s-worker2 -e @playbooks/vars/ubuntu-cleanup-worker2.yaml \
  -e jb_cleanup_mode=apply -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/410 \
  -e jb_cleanup_gc_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/410
```

Run from Joel's verified Kubernetes admin context, with `jb_cleanup_controller_context` available as an explicit override. The playbook verifies the target identity and eviction permission, records a PVC/workload baseline, checks cluster health and capacity, rehearses the normal eviction and checks the latest Velero state before draining. It uses kubelet-native garbage collection to reclaim unused runtime objects, with a bounded wait and an on-host recovery copy of the original kubelet configuration. It verifies the restored SHA-256 and kubelet recovery before returning the worker to scheduling. It then checks controller and PVC recovery, Cilium/Gateway/BGP and Ceph health, an RBD provision/write/read/remount/snapshot test, and workload-specific recovery. Worker1 also performs an authenticated MariaDB application-database query via its existing service before and after disruption. See the [Kubernetes garbage-collection guidance](https://kubernetes.io/docs/concepts/architecture/garbage-collection/).

The output includes measured free bytes before and after, actual log removals, journal vacuum results, native GC image and exited-container counts, kubelet log evidence and the original/restored checksum. If it runs out of eligible data, it restores the kubelet policy and verifies recovered workloads, then fails the capacity gate. If disruption fails unexpectedly, the playbook preserves the node cordon and reports the failed task and baseline path. If the connection is interrupted before restoration, the original file remains at `/var/lib/kubelet/config.yaml.tinydev-ubuntu-gc-original`. With the node still cordoned/drained and Joel's separate recovery approval recorded, the recovery playbook verifies and restores the exact original checksum reported in the cleanup plan, restarts kubelet and verifies Ready. Use the actual affected worker, original checksum and recovery approval:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/recover-ubuntu-cleanup-runtime.yaml \
  --limit k8s-worker1 -e jb_maintenance_host=k8s-worker1 \
  -e 'jb_gc_expected_checksum=REPLACE_WITH_REPORTED_SHA256' \
  -e 'jb_maintenance_approval=REPLACE_WITH_RECORDED_RECOVERY_APPROVAL_URL'
```

Retain the cordon pending reviewed cluster, service and storage recovery. A missing recovery marker, interrupted connection or unexpected checksum is triaged against the captured evidence and off-host recovery path.

If native GC and restoration of the original configuration were successful but the worker remains cordoned, resume placement and recovery using the original baseline path (printed by `Report the recovery baseline location` on the management host) and the original configuration SHA-256. This also handles a previous cleanup run whose free-space condition skipped the post-GC recovery tasks. After Joel reviews and approves the resumed operation under the relevant worker issue, run:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/resume-ubuntu-cleanup-recovery.yaml \
  --limit k8s-worker1 -e @playbooks/vars/ubuntu-cleanup-worker1.yaml \
  -e 'jb_cleanup_baseline_path=REPLACE_WITH_ORIGINAL_BASELINE_PATH' \
  -e 'jb_gc_expected_checksum=REPLACE_WITH_REPORTED_ORIGINAL_SHA256' \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/409
```

For subsequent cleanup runs with local reports, the playbook also saves the original baseline path and SHA-256 as `latest-recovery-vars.json` alongside the worker's report. Use it directly, without copying individual values from the playbook output:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/resume-ubuntu-cleanup-recovery.yaml \
  --limit k8s-worker1 -e @playbooks/vars/ubuntu-cleanup-worker1.yaml \
  -e @"$HOME/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker1/latest-recovery-vars.json" \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/409
```

The resume verifies the saved workload/PVC identities, restored configuration checksum, absence of an outstanding recovery copy, running services and exact worker/context. It performs the remaining ordinary scheduling, storage and application-data recovery checks without another drain or garbage collection. Compare the application-data query with the original cleanup baseline output. A failed recovery retains the cordon and reports the failed stage. Verify current free space, Ready and restored scheduling before proceeding to the next worker.

The stable-source playbook inspects the two exact files written by the repository's Noble proposed workflow and their current APT origins. It accepts only matching contents, makes private checksum-verified backups and disables just those copies, refreshes signed APT indexes without installing packages, then requires no active Noble proposed origin. The owner approves the exact nine-host scope under #411; application is serial and stops at the first failed host.

```sh
uv run ansible-playbook -i cluster.yaml playbooks/reconcile-ubuntu-stable-sources.yaml --limit masters:workers
uv run ansible-playbook -i cluster.yaml playbooks/reconcile-ubuntu-stable-sources.yaml \
  --limit masters:workers -e @playbooks/vars/ubuntu-stable-rollout.yaml \
  -e jb_stable_mode=apply -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/411
```

Review each successful origin/backup report and rerun the joined-host inspection. The joined pilot entrypoint below reuses the default cleanup and stable-source tasks, then preserves the exact held Kubernetes and runtime package versions through Noble preparation and Resolute reconciliation. Review the exact merged pilot source with Joel before running it.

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

## Joined-node pilot orchestration (#387)

After #385/#398 and the three remediation blockers (#409/#410/#411) are closed, Joel approved running one ARM64 and one AMD64 OS pilot before returning to the ESO and KSM Helm reviews (#328/#329). Their existing application/metrics health checks remain mandatory. Review the outcome of both pilots before any fleet rollout.

Start with `k8s-worker4`, which has only DaemonSets at the current placement check, no approved ordinary-workload interruption or emptyDir loss, and ample root and firmware space. Joel accepted its physical-access and reimage/reprovision recovery path. The checked-in `vars/ubuntu-pilot-worker4.yaml` records the exact inspected architecture and runtime packages/config, keyring hashes, existing restore record and three accepted CephX warnings. If new ordinary workloads, temporary volumes, or any different source/keyring/package state are found, the playbook stops before unreviewed disruption. The second AMD64 scope is selected from fresh placement and Ceph safe-to-stop evidence after ARM64 acceptance. It requires its own reviewed file, recovery path and workload-specific availability decisions.

From the merged Ansible checkout, Joel first runs the inspect mode using the reviewed admin context:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker4 -e @playbooks/vars/ubuntu-pilot-worker4.yaml
```

The inspect phase reports the held-package candidate simulation (stable updates may remain pending until the drained preparation), source plan, firmware and headroom, plus existing API/etcd, controller, ESO/KSM, database, network, Ceph, CSI and backup/restore health. Review the persistent JSON before approving the exact operation. Once Joel records the approval under #387, execute the same single-target scope:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker4 -e @playbooks/vars/ubuntu-pilot-worker4.yaml \
  -e jb_pilot_mode=apply \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387
```

The playbook verifies the target identity and policy, captures workload/PVC identities, checks existing backup and restore records, performs ordinary eviction, and preserves the cordon through host preparation, the LTS upgrade and post-release reconciliation. It holds Kubernetes 1.36.8, the existing Docker Noble containerd 2.4.2 build and gVisor `20261102.0`; simulates exact candidate pins to clear the upgrader's prerequisite; activates the new Pi boot assets if applicable; verifies actual Resolute/Linux 7.0+; restores verified third-party source definitions; aligns Docker containerd to `2.4.2-1~ubuntu.26.04~resolute`; preserves the gVisor package with its dated signed `20261102` suite, and retains the runtime holds pending pilot acceptance. The ordinary moving gVisor `release` suite had already advanced beyond the installed version, while the [dated repository](https://gvisor.dev/docs/user_guide/install/#specific-release) published the exact package for both architectures. The inspected old source files are backed up before disabling them. A source file containing unrelated or unknown entries stops reconciliation rather than overwriting it.

Before restoring scheduling, the playbook verifies the containerd configuration checksum, running services, actual host kernel and matching updated Ready node state, package versions, holds and signed sources. It then uncordons, checks the original cluster and PVC baseline, exercises RBD provision/write/read/remount/snapshot recovery and verifies an actual gVisor runtime pod scheduled to the upgraded worker with DNS. It rechecks service and storage recovery after the smoke tests. A failure after cordon retains isolation and records the failed stage. The report includes the boot, packages, config, source plan, original baseline, storage/gVisor checks and failed-stage details in `~/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker4/latest-pilot-apply.json`, with a unique per-run directory and individual phase JSON. Inspect mode writes `latest-pilot-inspect.json`. The agent can read these reports without extracting console output.

The pilot launches the release-upgrader as an independent remote Ansible async job and saves its job ID alongside the original baseline **before polling**. Polls use fresh SSH connections and the stable `/usr/bin/python3` interpreter path. The job can continue across a controller disconnect; temporary exact-version APT preferences remain while the job is active. When the owner wants to launch the job and return from the controller intentionally, add `-e jb_pilot_detach_after_launch=true` to the apply invocation. The report will show `detached`, and `latest-pilot-resume-vars.json` contains both the original baseline path and release job ID. If the observation or reconnect budget expires without a terminal result, the report identifies a detached job and its last connection error. Do not start another LTS transition.

The joined pilot uses a 30-second SSH connection timeout, a ten-minute idle connection reuse window and SSH keepalives for normal tasks. Read/check gates on the management host retry SSH reconnection three times and preserve a terminal delegated connection error in the pilot report. During a release transaction, polling uses a fresh connection with a 180-second SSH and privilege-escalation timeout. If the host becomes unreachable, the controller waits for SSH, sudo and the Ubuntu Python interpreter for up to one hour, checking at one-minute intervals before observing the same job again. The controller has a five-hour observation budget, covering the four-hour remote upgrade timeout and another hour to retrieve its terminal result. The saved pilot report includes each invocation’s SSH interruption count, last connection error and any detach reason. A terminal nonzero job result or failed verification still stops the stage. If SSH reports `agent refused operation` or `Permission denied (publickey)`, unlock the configured SSH agent and approve the key for the Ansible terminal. Follow the application-scoped approval and duration guidance in the [owner prerequisites](#owner-prerequisites-for-every-operation).

When a delegated gate fails before cordon, inspect the report and confirm the selected worker remains on Noble and schedulable with no release job ID before retrying apply. After cordon or job launch, inspect the latest saved phase and use the appropriate recovery path. A saved release job must be resumed with its original inputs.

Stop the original owner controller or let its deliberate detach finish before starting an independently approved resume. On a drained, cordoned worker, resume attaches to the saved release job if the new kernel has yet to boot, waits for an actual successful exit, verifies package-manager idle state, the installed Linux 7 kernel and held packages, and then activates the staged boot assets. It continues the reviewed source/runtime reconciliation and validates scheduling and workloads. It supports the original job while still on Noble or already on Resolute, and also supports a resumed reconciliation after the new kernel has booted. If a failure after uncordon leaves ordinary workloads on the worker, review a fresh drain scope before proceeding. If the host fails to boot, use the accepted physical-access and reprovision path.

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker4 -e @playbooks/vars/ubuntu-pilot-worker4.yaml \
  -e jb_pilot_mode=resume -e jb_pilot_prior_run_stopped=true \
  -e @"$HOME/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker4/latest-pilot-resume-vars.json" \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387
```

For an interrupted older pilot whose saved resume file predates the job-ID checkpoint, supply the verified original `jb_pilot_async_job_id` explicitly. The completion guard checks the original job result before rebooting a pre-activation worker. Recovery does not launch a second release upgrader.


### AMD64 pilot: worker7

The worker4 ARM64 pilot completed, including the resumed release job, Linux 7.0.0-1024-raspi, all five package holds, gVisor DNS and RBD recovery tests. All nine nodes returned to Ready and schedulable. For the second pilot, `k8s-worker7` has one Ceph OSD (OSD 1) and no monitor. Its read-only host inspection confirmed the normal Resolute LTS offer, the reviewed Noble pins, the unchanged containerd configuration and 89.4 GiB free on root. The live Ceph, workload, package and capacity checks remain mandatory in owner inspect and apply modes.

The owner accepted the planned singleton interruptions and the reviewed pod-local emptyDir disposal in `vars/ubuntu-pilot-worker7.yaml`, including Codex Triage Bridge session state, Matomo image-initialized web files (database stored separately), and Alertmanager silences/state. Cloudflared and CSI controller replicas are distributed. The recovery path is physical or remote console access and an accepted OS reimage/reprovision that preserves the Ceph OSD disks and identity. The policy requires the original PVC identities and successful Ceph, CNPG, service and storage recovery checks, plus named rollout reports. The playbook also tests the Matomo login page, Grafana database health endpoint and OAuth discovery from the management node before and after the upgrade. All three probes returned HTTP 200 in the read-only preparation check. If placement changes, inspect again and review any additional interruption or temporary-data scope.

From the merged Ansible checkout, run the owner preflight:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker7 -e @playbooks/vars/ubuntu-pilot-worker7.yaml
```

Review `~/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker7/latest-pilot-inspect.json`. Once the inspected evidence is accepted under #387, run the normal one-worker upgrade:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker7 -e @playbooks/vars/ubuntu-pilot-worker7.yaml \
  -e jb_pilot_mode=apply \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387
```

For intentional disconnect/resume, add `-e jb_pilot_detach_after_launch=true` to the apply command. Once the original controller has exited and the saved job ID is available, resume with the saved inputs. This attaches to the same release transaction and completes boot and recovery checks:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker7 -e @playbooks/vars/ubuntu-pilot-worker7.yaml \
  -e jb_pilot_mode=resume -e jb_pilot_prior_run_stopped=true \
  -e @"$HOME/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker7/latest-pilot-resume-vars.json" \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387
```

The final evidence is in `latest-pilot-apply.json` or `latest-pilot-resume.json` for worker7. Require success, actual Resolute/Linux 7.0+, all five holds, gVisor DNS, RBD recovery, original PVC identities, all Ceph OSDs up/in with active+clean PGs, and affected workload recovery. If the node fails to boot, use the console-based recovery path and preserve its existing OSD disks and identity. Review the two pilot outcomes with Joel before authorizing any fleet rollout.

### AMD64 EFI installation-device checks and failed package recovery

An AMD64 UEFI release transition requires the configured GRUB EFI installation devices to exist, point to FAT EFI System Partitions and include the mounted `/boot/efi` partition. The release playbook checks these before applying the upgrade and again during release verification. Inspect the current EFI boot identity and package configuration on the AMD64 hosts with:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/inspect-ubuntu-efi.yaml \
  --limit 'x64-masters:x64-workers'
```

Each host's read-only evidence is saved under `~/.local/state/ansible-k8s/ubuntu-efi/<host>/latest-inspect.json`. Review any missing GRUB installation-device alias before authorizing a release or kernel package operation. The inspection also reports the actual mounted partition, firmware BootCurrent entry, current by-id aliases, signed GRUB and shim package state, package locks and repair simulation. A stale device path can survive a disk replacement or hardware migration in the GRUB debconf installation selection, as recorded in [Ubuntu bug 1891721](https://bugs.launchpad.net/ubuntu/+source/grub2/+bug/1891721).

Worker7's original release job returned rc=1 while configuring `grub-efi-amd64-signed` and `shim-signed` because `/var/lib/grub/esp` referred to the missing `/dev/disk/by-id/scsi-0ATA_RS512GSSD310_EC120202A002359-part1`. The actual system reached Resolute userspace while still running the old kernel. The resume guard correctly stopped before reboot. Leave the worker running and cordoned, and run the EFI inspection limited to worker7. Review the exact persistent EFI partition alias and GPT PARTUUID against the mounted ESP and current firmware boot entry, confirm the recovery console, and record the approved repair under #387.

For this specific failed release transaction, pass the reviewed EFI recovery values to the original pilot resume command. `jb_pilot_efi_recovery` must be explicitly enabled, with `jb_pilot_efi_recovery_approval`, `jb_pilot_efi_stale_device`, `jb_pilot_efi_expected_device` and `jb_pilot_efi_expected_partuuid` set to the approved evidence. Supply those values through a reviewed per-worker extra-vars file. The resume requires the same original job and original workload baseline. A different exit code or failure message stops the run. The recovery validates the actual mounted EFI partition and firmware entry before any write, saves root-owned copies of the original GRUB selection, menu and Ubuntu ESP files, corrects the reviewed stale installation and disk-change selections, configures only the pending signed GRUB and shim packages, and regenerates the boot menu. It requires a clean package audit, dependency repair simulation, valid EFI selection, Linux 7 boot menu and bootloader files before the standard kernel reboot and remaining workload recovery. Persistent recovery checkpoints retain the original rc=1, repair approval, before/after readback and backup path.

The owner inspection on worker7 verified `/dev/sda1` is the mounted FAT EFI System Partition, referenced by fstab UUID `E573-A091` and the current Ubuntu firmware entry with GPT PARTUUID `abbad7ff-38f0-4412-b982-85c4f0c78705`. The SSD's new stable alias is `/dev/disk/by-id/ata-RS512GSSD310_EC120202A002359-part1`. Both GRUB selection fields have been reviewed. Only the signed GRUB and shim packages remain unconfigured; the APT repair simulation proposes no installations or removals. The five holds and installed Linux 7.0.0-48-generic kernel remain intact. After owner review and merge of the exact recovery revision, execute:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-joined-worker.yaml \
  --limit k8s-worker7 \
  -e @playbooks/vars/ubuntu-pilot-worker7.yaml \
  -e @playbooks/vars/ubuntu-pilot-worker7-efi-recovery.yaml \
  -e jb_pilot_mode=resume -e jb_pilot_prior_run_stopped=true \
  -e @"$HOME/.local/state/ansible-k8s/ubuntu-cleanup/k8s-worker7/latest-pilot-resume-vars.json" \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387 \
  -e jb_pilot_efi_recovery_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/387
```

## Fleet rollout planning (#389)

After Joel accepted both joined pilots in #387, he prioritized the remaining fleet rollout. The six outstanding workers are `k8s-worker1`, `k8s-worker2`, `k8s-worker3`, `k8s-worker5`, `k8s-worker6` and `k8s-worker8`. The single `k8s-master-amd` control plane is a separate stage. Refresh the read-only host, AMD64 EFI, workload placement and Ceph evidence across the full inventory before selecting a first worker:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/inspect-ubuntu-fleet.yaml --limit masters:workers
```

The audit writes the complete host reports to `~/.local/state/ansible-k8s/ubuntu-fleet/<host>/latest-inspect.json`, AMD64 EFI reports to `~/.local/state/ansible-k8s/ubuntu-efi/<host>/latest-inspect.json`, and the current ordinary-pod owners, per-node ready replica distribution, PVC/emptyDir/hostPath references, PDB blockers, aggregate capacity and Ceph safe-to-stop results to `~/.local/state/ansible-k8s/ubuntu-fleet/latest-placement.json`. A reported blocker or stale/missing host report requires review. The report is a snapshot, so re-run the placement check before selecting the next worker and the exact joined worker inspect/apply immediately before disruption.

The full owner audit on 22 December confirmed all seven outstanding hosts offer the normal 26.04.1 release, all are stable-source Noble with clean package configuration, exact Kubernetes and runtime pins, and at least 15 GiB root headroom. All four remaining Pi workers meet the minimum EEPROM date; the AMD64 control plane and workers6/8 have valid current EFI installation selections. Worker4's Resolute firmware package offers a newer EEPROM, suitable for a separate approved firmware maintenance window. All workers met aggregate request headroom and Ceph safe-to-stop in the placement report. Its initial Ceph-health result incorrectly omitted the three accepted CephX warnings; the corrected audit config passes the reviewed warning allowance explicitly and continues to block any new warning. Re-run the full health gate in each worker preflight.

Joel confirmed physical access and an accepted OS reimage/reprovision path for all workers irrespective of architecture, preserving persistent data and the existing Ceph monitor and OSD disks and identities. Worker6 and worker8 also have accepted remote console where available. This approval covers recovery planning; every stage still requires its reviewed workload, temporary data and capacity scope. The single control plane's recovery and outage are separately reviewed.

Worker1 is the first remaining worker, with 18.82 GiB root headroom, current EEPROM and only active DaemonSets at the audit. Worker2 hosted Matomo; worker3 hosts one Ceph monitor and 1Password Connect; worker5 hosts the ESO webhook/cert controller and several singletons; workers6 and 8 host both monitors/OSDs and concentrated workloads. Recheck all placements after each drain. The exact per-worker availability, emptyDir, package/keyring/config and recovery policy must be reviewed before invoking the existing one-worker upgrade. Keep Cilium, ESO, KSM, Kubernetes 1.36.8, gVisor and Ceph/CSI recovery gates active throughout.

The approved fleet-wide interruption list, owner-specific emptyDir and hostPath allowances, host-specific runtime hashes and recovery policy are in `playbooks/vars/ubuntu-fleet-rollout.yaml`. Joel accepted the reviewed singleton interruptions and transient storage disposal for the serial rollout, including Prometheus historical metrics and Alertmanager state. Unknown outage owners, new temporary/hostPath volumes, blocked PDBs, unknown controllers, active Velero operations or failed capacity/health checks stop the stage. PVCs and Ceph disks remain protected. Each single-host stage reruns the full preflight and must verify recovery before the fleet controller starts the next host. The approved sequence is worker1, worker2, worker3, worker5, worker6, worker8, then the separately approved `k8s-master-amd` outage.

From the merged, reviewed checkout, run the complete scope inspection (no disruptive actions):

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-fleet.yaml
```

Review the saved inspection, then apply the entire ordered rollout with one owner approval reference for the fleet and the separately approved control-plane outage:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-fleet.yaml \
  -e jb_fleet_mode=apply \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389 \
  -e jb_control_plane_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389
```

The controller records a private `~/.local/state/ansible-k8s/ubuntu-fleet/rollout/latest-inspect.json` or `latest-rollout.json`, logs for each exact single-host Ansible invocation and per-stage replayable inputs. Transient SSH and sudo failures during the release transaction use the reconnect budget described above. The fleet stops even if the child Ansible exit is zero when the job has detached after that budget or its completion evidence is incomplete. Restore SSH authorization and resolve the reported blocker; after the previous controller and child have exited, attach to the saved fleet run:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-fleet.yaml \
  -e jb_fleet_mode=resume -e jb_fleet_prior_run_stopped=true \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389 \
  -e jb_control_plane_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389
```

Resume uses the original approved scope and saved job/baseline inputs. Runtime reconciliation on a resumed, still-drained node reapplies the containerd restart before verifying the daemon, including when the prior package transaction completed but its restart was interrupted. All release upgrade and reconciliation plays use the stable `/usr/bin/python3` interpreter for Ubuntu hosts, including final verification and handlers. The play-level default uses the controller’s Ansible Python interpreter for delegated local tasks. Completed stages are retained and only a verified unfinished stage may continue. If the last durable checkpoint proves a host was drained and that release launch had yet to begin, resume reuses that original baseline while the Noble host stays cordoned. It verifies no release preference, upgrader, active package lock or incomplete package configuration exists, checks the node inventory and reruns the host and cluster preflight against the original baseline before completing the held stable preparation and launching the first release job. Previously applied runtime holds are accepted during this recovery. A checkpoint at or after the prepared release boundary without a saved job ID is ambiguous and stops for reviewed recovery. A terminal release failure also stops for its specific reviewed repair. Use the saved stage vars and report to run the specific known recovery, retaining the original fleet run ID; then resume the fleet. A successful manual recovery is adopted only after verifying its matching report and live node. Do not start another release transaction or remove an existing cordon on an uncertain host. No per-worker PRs or owner approval prompts are required for the reviewed scope. Changes beyond that scope require review.

### Temporary fleet SSH credential

Inspection remains read-only. Before apply or resume executes a remaining stage, the controller checks the selected owner context can patch the pending nodes and create evictions. It generates a unique Ed25519 maintenance identity and uses the existing owner SSH approval to install the public key only on remaining stage targets, including the management/control-plane host. Each authorization has a UTC `expiry-time` (24 hours by default, configurable using `-e jb_fleet_credential_hours=48` within the 6–48 hour range), with forwarding and user RC disabled. The controller verifies the exact public key options and new SSH/sudo access on every required host using an isolated SSH configuration, without the 1Password agent or cached owner connections. Existing owner keys and accounts remain in place. See [OpenSSH authorized keys options](https://man.openbsd.org/OpenBSD-7.8/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT).

The unencrypted, generated private key is kept in a `0700` per-run directory with file mode `0600` to support unattended operation and controller restart. It is never added to the repository or copied to any node. The public identity, fingerprint, expiry, per-node installation/verification/revocation status and paths are persisted under `~/.local/state/ansible-k8s/ubuntu-fleet/rollout/<run-id>/maintenance-ssh/latest.json`. The fleet report points to this manifest. A failed or interrupted run retains the identity and lists nodes that may still authorize it. Re-run the normal fleet resume command to use the same key while it remains valid. Before starting another stage the controller requires five hours of remaining validity to cover the release and reconnect budgets. If the key expires or has insufficient time on resume, it revokes the old authorization first (using the owner SSH approval if required) and mints another bounded key.

After every node and the final fleet gate pass, the controller removes the exact temporary public key from all attempted nodes and deletes the local private key and SSH connection configuration. All revocations must succeed before fleet success is reported. If revocation fails, the controller retains the key and manifest and reports pending nodes. Resume retries finalization, or the owner can explicitly revoke the credential without running an upgrade after the original controller has exited:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-ubuntu-fleet.yaml \
  -e jb_fleet_mode=cleanup-credential -e jb_fleet_prior_run_stopped=true \
  -e jb_cleanup_controller_context=kubernetes-admin@kubernetes \
  -e jb_maintenance_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389 \
  -e jb_control_plane_approval=https://github.com/jhbutler-net/BareMetalK8s/issues/389
```

An expired key requires the configured owner SSH approval to remove its public authorization. The manifest distinguishes successful removals from uncertain attempts, and manual cleanup preserves the existing fleet progress for a later resume. A running controller holds the fleet lock, so neither a new controller nor manual cleanup can change its credential concurrently.


### Verified Rook monitor failover during the fleet rollout

During worker3 maintenance, Rook replaced monitor `l` on worker3 with `m` on worker7 after its automatic failover timeout. The owner [accepted the verified replacement and future one-for-one Rook-managed monitor failovers](https://github.com/jhbutler-net/BareMetalK8s/issues/389#issuecomment-7976074959) within this specific fleet run. The original baseline is kept. The reviewed policy allows only the selected node's retired monitor deployment and, if that node hosts no remaining Ceph daemon, its two Rook-created crashcollector/exporter deployments to be absent. For the original worker3 checkpoint, the exact `l` to `m` substitution and baseline path are recorded. Subsequent captures include the original Ceph topology. At recovery the gate requires the reviewed CephCluster UID and FSID, all three monitors in quorum with matching endpoints on distinct nodes, all original OSD UUIDs and placements, all PGs active+clean, the accepted health warnings, and Ready Rook-owned monitors, OSDs and collectors on the current daemon nodes. All other workload identities and PVC bindings remain strict. The existing RBD and gVisor smoke tests and service recovery gates must still pass before the next host. No monitor is manually removed or recreated by the maintenance workflow. See [Rook monitor health](https://rook.io/docs/rook/latest/Storage-Configuration/Advanced/ceph-mon-health/).

### Verified retirement of temporary Studio iteration environments

During the final control-plane maintenance interval, the owner [confirmed the intentional retirement of both Studio iteration namespaces](https://github.com/jhbutler-net/BareMetalK8s/issues/389#issuecomment-7992512584), including their temporary database PVCs. The reviewed policy is restricted to the existing fleet run, control-plane stage and exact checksum-verified original backup baseline. The gate requires both namespaces and all listed iteration deployments, CNPG clusters, ExternalSecrets and PVC bindings to be absent. Every other original resource and PVC binding retains its original recovery requirement. The original baseline and backup are preserved, and the workflow makes no iteration namespace or data deletions.

The control-plane stage uses the same host package/source workflow without gVisor and an explicit separate authorization. It verifies the current kubeadm config and certificate validity, static manifests, API audiences, issuer, local etcd and disabled kube-proxy; captures the original workload baseline and a fresh checksum-verified off-host etcd snapshot with offline restore validation and protected host/PKI archive under `~/.local/state/ansible-k8s/ubuntu-control-plane-backup`; then cordons and evicts ordinary pods before host maintenance. The original static configuration and API/etcd recovery must be verified before uncordoning. Targeted gVisor and RBD canaries use the already recovered worker7. All nine node versions, Ready and schedulability are rechecked at the end; final owner fleet acceptance includes the fresh control-plane backup, workload/storage evidence, and a successful scheduled Velero backup after the rollout.

## Joined workloads and control plane

Use `cluster.yaml` and limit to one current worker. All host checks above apply and the owner must perform availability prerequisites for every stage. After verified host boot, confirm API readiness and fresh node Lease, Cilium agents and health before uncordon. Verify Ceph quorum, OSD up/in and all PGs active+clean, no new warnings, CSI controller/node readiness, DNS, service connectivity and BGP peers/Gateway traffic. Joel checks the node's gVisor runtime if labelled enabled using an explicitly targeted smoke workload, then an RBD disposable PVC provision/attach/write/read/remount and snapshot recovery on both pilot architectures. Where scheduling is required, owner authorizes uncordon after host and infrastructure gates, then verifies actual workloads, consumer/data recovery and backup. Stop and isolate if any check fails. Re-evaluate availability, including singleton databases, Prometheus temporary data and pod placements before each next worker. Refer to the existing [Kubernetes patch runbook](kubernetes-1.36-patch-alignment.md) for detailed baseline commands and recovery gates, using fresh stage-specific decisions and no temporary patch exceptions.

The control plane is deliberately excluded from the worker playbooks. Prepare its dedicated owner procedure after both pilots: fresh verified off-host etcd snapshot and restore check, kubeadm/static manifests, custom issuer/audiences, disabled kube-proxy, PKI and config backups; confirm recovery console and explicit API outage. Use the same reviewed stable release and exact package/hold policy, perform normal LTS upgrade and reboot from console, align package sources/containerd, then confirm etcd, API readyz, static pods, auth, DNS, Kubernetes patch, workload/network/storage recovery and fresh backup before closing fleet acceptance. Do not use the worker drain workflow for this single control plane.
