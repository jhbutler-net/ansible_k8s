# TinyDev Kubernetes 1.36.8 patch alignment

Tracking: [BareMetalK8s #385](https://github.com/jhbutler-net/BareMetalK8s/issues/385).
Future replicated database availability is [#391](https://github.com/jhbutler-net/BareMetalK8s/issues/391).

## Baseline and scope

All nine nodes were Ready on Ubuntu 24.04.5. `k8s-master-amd` and its API,
scheduler and controller manager were v1.36.0; eight worker kubelets were
v1.36.6. Official Ubuntu APT indexes contain `kubeadm`, `kubelet` and `kubectl`
version `1.36.8-1.1` for AMD64 and ARM64. The shared version pin is in
`playbooks/vars/k8s.yaml`. The routine upgrades only these packages. It preserves
the single control-plane endpoint, custom API audiences and disabled kube-proxy.
Read [the upstream kubeadm procedure](https://v1-36.docs.kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-upgrade/).

Joel executes the reviewed playbook using the existing owner SSH and Kubernetes
admin credentials. One approval covers the complete run and all reviewed inputs.
The playbook is sequential: all-host and cluster preflight, manual-window
control-plane operation automated through Ansible, then one worker at a time.
The `patch-workers` inventory group orders worker2, worker4, worker1, worker5,
worker3, worker7, worker8 and worker6. It stops on the first failed check and
never asks for a separate approval between nodes. Initial use is blocked until
all documented prerequisites and the selected policies are satisfied.

## Before the run

- Review the exact Ansible diff and commit. Use the real `cluster.yaml` and
  existing owner SSH credentials, the locked `uv` environment and owner
  `/etc/kubernetes/admin.conf` on the master. Confirm that the admin configuration
  and inventory target TinyDev. Execute the full inventory without `--limit`.
- Check `ctr` can access containerd's `k8s.io` namespace on the master.
  The validation and recovery tools run in temporary containers from the exact
  cached digest of the running etcd image. The expected current image is
  `registry.k8s.io/etcd:3.6.8-0`; preflight checks both tool versions against the
  live member. Endpoint status and membership use the advertised client URL
  that kubeadm discovers from the etcd static-pod annotation; the registered
  member peer URL must also match the active master address. Health also checks
  loopback. Host package installations are unnecessary. The online client
  receives host networking and read-only mounts of the healthcheck credentials;
  offline snapshot verification and restore only mount the backup directory.
  Record the image digest and keep it available for recovery. See
  [etcd recovery](https://etcd.io/docs/v3.6/op-guide/recovery/).
  `python3`, `kubectl`, `ctr`, `curl`, `tar` and package tooling must be usable there.
  Supply a private absolute off-host directory outside the Git checkout with
  enough disk for the protected etcd/config archive. The playbook validates
  etcd endpoint health, member state and alarms, snapshots, performs an offline
  restore check, and fetches the two backup artifacts with checksums under a
  0700 directory and 0600 artifact permissions.
- The playbook requires an existing approved Ceph CLI path. The default is the
  Rook toolbox Deployment in `rook-ceph`; that Deployment was absent at the
  last read-only inspection. Set `jb_k8s_ceph_command` to the master's verified
  existing owner-side Ceph command as an argument list or prepare the toolbox
  through its owning Rook procedure. The playbook will fail if this is unavailable.
  No Ceph credentials are emitted.
- Reconcile the four reviewed BareMetalK8s CNPG manifests and the Job Scraper
  owner configuration for `postgres/postgres-grafana`, `postgres/postgres-argo`,
  `rag-service-ns/postgres-rag`, `tinydev-auth/oauth-db`, and
  `job-scraper/job-scraper-postgres`. Joel explicitly selected planned downtime
  for all five singletons. Their operator-managed setting is `instances: 1`
  and `enablePDB: false`, preserving PVC reuse. The playbook rejects an
  unexpected instance count, disabled PVC reuse or remaining generated PDB.
  Confirm Job Scraper ownership and privately recover the complete Helm release
  values before adopting its chart change. Do not overwrite live configuration
  with partial Helm values or directly delete generated PDBs.
- Review other singleton/colocated workloads and ephemeral data loss in
  `playbooks/vars/k8s-patch-policy.example.yaml`. This is a candidate list, not
  an automatic acceptance. MariaDB, Hermes, some monitoring components and
  other singletons can have outages until they reschedule on another eligible
  node; Prometheus and Alertmanager use emptyDir state that may be lost. Adjust
  the approved list or configure workload owners for availability. Confirm
  spare capacity, storage and scheduling constraints. The playbook checks actual
  pod placement/PDBs and rejects unidentified downtime, discarded emptyDirs and
  unfinished ordinary Jobs before a drain. Additional approved application
  probes can be supplied as command argument lists (`jb_k8s_service_probes`),
  to be executed as root on the master. No secrets belong in the policy file.
- Accept the named existing Ceph authentication warnings explicitly in the
  reviewed policy or resolve them before proceeding. The playbook verifies
  Ceph quorum, all OSDs up/in, active+clean PGs, utilization and per-node
  safe-to-stop. Backup `weekly-full-bup` is the default source schedule; latest
  successful backup age is bounded by `jb_k8s_backup_max_age_hours` (168 by
  default, review against the selected RPO). The prior accepted OAuth
  application-data restore `velero-post119-recovery` must remain Complete;
  supply a different verified restore name if appropriate.

## Run preflight and complete upgrade

Review and copy the policy example and edit it to record accepted downtime and
emptyDir loss, existing warning acceptance and any additional service probes.
All approved values are supplied up front. By default the five selected CNPG
singleton downtime choices are already configured. Keep the example file as a
review candidate until the full policy is accepted.

Run preflight without package installation or Kubernetes upgrade:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-kubernetes-patch.yaml -e @/absolute/path/reviewed-policy.yaml
```

This checks host package availability and installed versions, establishes
the kubeadm, kubelet and kubectl package holds and verifies them, then checks
service health and free space;
reads kubeadm configuration and validates certificate expiration using its JSON
`residualTime` field. An absent `super-admin.conf` is expected on a joined
control-plane node; all other reported certificates and CAs must be present
and valid. It validates the databases,
workloads, eviction budgets, all nodes, etcd, Ceph, BGP, Gateways, monitoring,
External Secrets, Velero, and application probe baseline. It rehearses worker
server-side drains. It refreshes APT metadata and exercises disposable SQL
transactions. Establishing package holds is an intentional preflight action;
package versions and workload configuration are preserved.
Resolve reported blockers before approving execution. Apply mode normally repeats
preflight. When the immediately preceding validation-only run succeeded using
the same inventory and reviewed policy, explicitly pass
`jb_k8s_preflight_completed=true` to omit the repeated initial full preflight.
This is an operator acknowledgment of successful preflight for the approved
execution window. Apply still reads the current control-plane configuration and
captures workload and PVC identities before making changes. Every worker retains
its own package, drain, storage and recovery checks.

After approving the exact revision and policy, run the entire serial procedure:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/upgrade-kubernetes-patch.yaml -e @/absolute/path/reviewed-policy.yaml -e jb_k8s_apply=true -e jb_k8s_preflight_completed=true -e jb_k8s_local_backup_dir=/absolute/private/backup/path
```

There are no per-node prompts. The playbook:

1. Completes or reuses the successful preflight, captures and validates the
   off-host recovery backup, and
   proves RBD provisioning, DNS, same-volume remount and snapshot restore on an
   ARM64 and AMD64 worker. It persists the existing API audiences in kubeadm
   ClusterConfiguration while preserving other arguments. Kubeadm plan and
   dry-run must succeed before `kubeadm upgrade apply --yes`. It aligns kubelet
   and kubectl and reapplies package holds even on a failed package operation.
2. Waits for the API and target version, verifies API audiences, etcd and the
   absence of kube-proxy, and checks all cluster components and probes before
   beginning the serial worker stages.
3. Before each worker, refreshes package/cache and cluster health evidence,
   checks the current workload policy and Ceph safe-to-stop, cordons, rechecks
   live placement and performs a server-side dry-run of eviction. It drains
   via the normal Eviction API, rejects remaining nonterminal workload pods,
   upgrades kubeadm first, then kubelet/kubectl, and validates the target package
   versions, holds, runtime and Ready condition. It uncordons only after these
   checks pass. `--delete-emptydir-data` is used only after the automated
   per-owner emptyDir policy check. No `--force` or `--disable-eviction` is used.
4. Validates recovery after every worker through the master: API/etcd,
   all controllers and DaemonSets, CNPG readiness and disposable read/write
   transactions, preserved PVC identities/bindings, Ceph quorum and PGs,
   BGP advertisements, Gateway LAN TLS probes, KSM Prometheus scrapes, ESO
   readiness and backup health. It also creates a disposable unique RBD namespace
   to verify provision, remount and snapshot restore on the changed worker.
   It cleans its successful canary namespace and retains a failed one for review.
5. Verifies all nine nodes and the API at the target version. Using the existing
   Velero schedule template, it runs a fresh full backup containing an isolated
   RBD marker, restores that namespace to a different namespace, checks distinct
   volume identities and the marker from the opposite node architecture, then
   repeats the final cluster acceptance checks. The backup and restore records
   remain as evidence. The earlier real OAuth application-data recovery was
   verified under #326; the new final restore tests the current full backup and
   actual persistent canary data path.

## Resume a recovered partial worker rollout

If a worker stage is interrupted, inspect the node, package versions and Ceph
before resuming. If the target is healthy at its prior patch and the operator
has confirmed that the maintenance process is stopped, uncordon it to let
node-bound storage recover. Wait for the expected OSDs, monitor quorum, and
active+clean PGs. Do not resume while a worker is cordoned or storage is degraded.

After the cluster has recovered, the resume playbook checks the already-aligned
control plane and compares the live workload and PVC identities with the
original approved run's baseline. Keep the original baseline on the master
under `/var/tmp/kubernetes-patch-<run-id>-baseline.json`. Select the master
for validation plus only the remaining intended workers; workers are patched
serially in inventory order. A stage remains marked incomplete until its full
postchecks succeed, so an interrupted SSH connection cannot advance the rollout.

```sh
pb=playbooks/resume-kubernetes-worker-patch.yaml
policy=/absolute/path/reviewed-policy.yaml
baseline=/var/tmp/kubernetes-patch-<run-id>-baseline.json
uv run ansible-playbook -i cluster.yaml "$pb" -T 60 \
  --limit masters,k8s-worker7,k8s-worker8 -e "@$policy" \
  -e jb_k8s_apply=true -e "jb_k8s_resume_baseline_path=$baseline"
```

If a long drain repeatedly loses its SSH connection to the control plane,
select the controller's administrative Kubernetes context explicitly using
`-e "jb_k8s_controller_drain_context=$context"`, where `context` is the
operator's verified context. The worker node UID is compared against the
master's admin context and eviction/node patch permissions are checked before
cordon. The server-side drain rehearsal and real eviction drain then run on
the controller, avoiding the SSH connection for those two commands. All other
stage checks and host upgrades retain their existing execution paths.

For the final remaining workers, add `-e jb_k8s_resume_finalize=true`. This
requires all nine nodes to have aligned to the target, then runs the full final
cluster and Velero recovery acceptance from the original patch playbook.

## Failure and recovery

### Etcd advertised-address certificate repair

The first kubeadm apply stopped before static-pod upgrade because etcd's server
and peer certificates from the control-plane migration contain the temporary
`192.168.88.209` SAN instead of the active `192.168.88.200` address. The API
remained ready on v1.36.0 and all workers remained unchanged. A validated
snapshot and configuration archive were captured before this attempt.
The owner repair plan subsequently found the single member still registered
`https://192.168.88.209:2380` even though the static manifest already listens
and advertises `https://192.168.88.200:2380`. Correct that registered peer URL
through the supported `etcdctl member update` command while the existing single
member is healthy on loopback. Verify the member name, exact ID, old peer URL
and live client URL before using `--peer-urls=https://192.168.88.200:2380`, then
confirm membership before the controlled restart. See
[etcd runtime reconfiguration](https://etcd.io/docs/v3.6/op-guide/runtime-configuration/).

The owner-reviewed incident script checks the exact master, versions, single
member topology and loopback/API health. It uses the existing etcd CA to stage
and verify new server and peer certificates for the active master address.
Its `--apply` mode backs up the original certs/keys and static manifest locally,
briefly stops only the static etcd pod, replaces the two certificate/key pairs,
starts etcd and checks both the advertised and loopback endpoints and API. If
health recovery fails, it attempts to restore the original certificate pair.
The etcd data directory and existing member configuration are preserved.

From the reviewed Ansible checkout, with owner SSH credentials:

```sh
repair=scripts/repair-tinydev-etcd-sans.py
uv run ansible -i cluster.yaml masters -b -m script -a "$repair"
uv run ansible -i cluster.yaml masters -b -m script -a "$repair --apply"
```

Review the plan output before applying during the approved control-plane
interruption window. Record the successful advertised endpoint check and the
protected originals location. Re-run the approved patch apply with the fresh
recovery backup after this incident is resolved. See
[kubeadm reconfiguration](https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-reconfigure/)
and [etcd TLS](https://etcd.io/docs/v3.6/op-guide/security/).

Ansible `any_errors_fatal` and worker `serial: 1` halt the entire play. A failed
worker drain or incomplete package upgrade leaves the target cordoned; a node
that failed post-uncordon validation is not automatically modified again. Review
actual placement, volumes, health and kubelet/kubeadm logs before choosing the
recovery action. Package holds are restored even if a task fails after unhold.
Do not rerun a partially failed upgrade until the target state and prior evidence
are understood. Preserve the failed canary namespace for diagnosis. Do not use
forced eviction, delete original PVCs or bypass PDBs to continue.

For a failed control-plane step, keep workers untouched. Inspect kubelet and
container logs, etcd health, static-pod backups and the tested etcd/off-host host
configuration backup. Recovery of etcd/PKI/manifests is an owner-reviewed
incident operation using the matching official guidance; no automatic downgrade
or data-dir reset is attempted.

The automated checks are required but cannot guarantee that a live operation
will not encounter a new race, scheduling constraint, network or storage failure.
Retain the run log, exact revision, backup/restore IDs, accepted outages and
final evidence against #385. The owner records acceptance before closing it.

## Validation status

The source is a draft for review. Static Ansible lint/syntax and offline gate
unit checks do not execute live host or cluster operations. Do not run apply
mode until the reviewed workload settings, preflight and approval are complete.

### Check output and category controls

See [Kubernetes patch validation controls](kubernetes-patch-checks.md) for the
complete check catalogue, per-phase output and the `jb_k8s_disabled_checks`
extra variable accepted by the full and resume playbooks.
