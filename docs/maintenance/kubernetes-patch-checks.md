# Kubernetes patch validation controls

All check categories are enabled by default. Both the full alignment and worker
resume playbooks accept an explicit list of categories to skip for that
invocation. Use a JSON extra-vars argument or put the same list in the operator
policy file.

```sh
-e '{"jb_k8s_disabled_checks":["ceph-safe-to-stop","metrics"]}'
```

An empty list enables every category. Unknown names are rejected. The playbook
prints the enabled and disabled categories before starting. The individual
cluster check tasks print their phase, category and observed results; a failed
check stops the stage and provides the failure reason. A skipped cluster check
prints its category and reason. Native checks show task success or failure and
print relevant results, with sensitive backup artifacts protected.

Checks apply to the phases listed below. Recovery checks retry a failing
category for up to ten minutes (with the existing per-command timeouts).
Ansible reports the output when that category completes or fails. The RBD
canary and final Velero backup/restore can take longer.

| Category | What it validates | Phase |
| --- | --- | --- |
| workflow | Full inventory or explicit resume subset, apply/check-mode prerequisites, policy bounds, protected backup destination, control-plane/preflight completion, previous worker completion | Entry, before control plane and workers |
| controller-context | Matching node UID from master and controller, permission to create Evictions and patch node | Before worker cordon when local context is used |
| platform | Ubuntu Noble, supported ARM64/AMD64 | Host preflight |
| package-availability | APT index refresh and exact target version available for all three packages | Host preflight |
| package-versions | Installed minor and target ceiling, kubeadm version, exact installed versions after upgrade | Host preflight and package upgrade |
| package-holds | Expected kubeadm, kubelet and kubectl holds present | Host preflight and package upgrade |
| host-runtime | containerd and kubelet running | Host preflight and package upgrade |
| host-capacity | At least 2 GiB and 10,000 available inodes on root, kubelet and containerd filesystems | Host preflight |
| control-plane-config | Same-minor API version, kubeadm configuration version, local etcd path, endpoint, issuer, API audiences, kube-proxy disabled before/after | Control plane |
| certificates | kubeadm certificate/CA report present, required certificates exist and are unexpired; missing optional super-admin.conf allowed | Initial preflight |
| kubeadm-plan | kubeadm upgrade plan and dry-run | Control plane before applying |
| backup-validation | Etcd snapshot status and offline restore, off-host artifact checksum verification | Control plane recovery preparation |
| drain-rehearsal | Server-side dry-run drains | Initial preflight and after cordon |
| drain-completion | Remaining pods are terminal, DaemonSet or mirror pods | After drain |
| api | API readyz and target API version after control-plane patch | Cluster preflight, before, after, final |
| etcd | One stacked member, advertised client/peer addresses, local and advertised endpoint health, alarms, tool versions matching etcd | Cluster preflight, before, after, final; snapshot preparation |
| node-state | Expected nodes, Ready, schedulable, no memory/disk/PID pressure, approved minor and required target version; cordon during drain; post-package node readiness/version | Cluster preflight, before, drain, after, final, package upgrade |
| database-policy | Approved singleton CNPG configuration, PVC reuse, generated PDB removal | Cluster preflight, before, after, final |
| eviction-policy | Owner/controller resolution, distributed replicas or approved downtime, reviewed emptyDir and matching PDB allowance | Cluster preflight, before, drain |
| capacity | Aggregate CPU and memory request headroom on remaining workers | Cluster preflight, before, drain |
| controllers | Deployment and StatefulSet desired replicas ready and current generation, DaemonSet readiness/update | Cluster preflight, before, after, final |
| databases | CNPG instances ready, primary exists, SQL temporary-table read/write transaction | Cluster preflight, before, after, final |
| pvc | All PVCs Bound | Cluster preflight, before, after, final |
| external-secrets | ExternalSecrets, SecretStores and ClusterSecretStores ready | Cluster preflight, before, after, final |
| gateways | Gateway Programmed, HTTPRoute parent Accepted/ResolvedRefs, configured HTTPS probes through normal DNS | Cluster preflight, before, after, final |
| bgp | Expected number of Cilium BGP peers established with advertised routes | Cluster preflight, before, after, final |
| metrics | Successful kube-state-metrics Prometheus scrape | Cluster preflight, before, after, final |
| service-probes | Operator-configured service test commands (Gateway HTTPS via normal DNS) | Cluster preflight, before, after, final |
| ceph-health | Accepted health warnings, three monitors/quorum, three OSDs up/in, all PGs active+clean, OSD utilization | Cluster preflight, before, drain, after, final |
| ceph-safe-to-stop | Ceph OSD and monitor ok-to-stop on target worker | Cluster preflight, before, drain |
| velero | Backup locations available, no active backup/restore, completed backup within RPO, approved restore completed | Cluster preflight, before, after, final and final recovery prerequisite |
| baseline | Capture and compare original workload identities, PVC UIDs and PV bindings | Cluster preflight/capture, before, after, final |
| rbd-canary | Provision RBD PVC, write marker, DNS, remount, snapshot and restored marker | Before control-plane upgrade and after each worker |
| velero-recovery | Fresh full scheduled backup with CSI data movement, isolated restored marker and distinct PVC/PV across architectures | Final acceptance |

The list controls validation categories. The actual package hold/unhold actions,
kubeadm upgrade, eviction-based drain, cordon/uncordon, snapshot creation and
off-host backup transfer still execute in apply mode. Data discovery required
for an operation (such as reading the current kubeadm configuration and finding
the deployed etcd image) still executes. A skipped category records reduced
validation for the run. The normal Eviction API continues enforcing PDBs.

### Post-deployment Gateway load-balancer validation

The automated maintenance gates verify Gateway and HTTPRoute status, BGP peering
and advertisements, and HTTPS application availability using normal DNS. The
direct Gateway VIP path is an independent operator validation after deployment.
Legacy service-probe curl overrides for the configured Gateway VIPs are removed
when executing the maintenance gates, including on resume of a saved fleet run.

From an operator client on a network with routing to the Gateway VIPs, test both
Gateways with the correct hostname and TLS verification:

```sh
curl --fail --show-error --silent --max-time 20 \
  --resolve on.jhbutler.info:443:192.168.86.1 https://on.jhbutler.info/test
curl --fail --show-error --silent --max-time 20 \
  --resolve test.tinydev.build:443:192.168.86.3 https://test.tinydev.build/
```

Record the results of both checks in the post-deployment acceptance evidence.
