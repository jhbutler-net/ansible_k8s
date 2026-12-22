# Ansible k8s for Ubuntu on Raspberry PI nodes

This set of playbooks is built out to pre-configure my worker and master nodes for a k8s cluster and represents my first forray into Ansible.

I'm sure there's plenty of improvements that could be made here but for now this provides me with a basic level of automation and control over the nodes.

You can find more details on what I'm working on over at [my blog](https://techhub.jhbutler.net/). 

## Kube-apiserver service-account audiences

The active Kubernetes playbook manages the kubeadm-generated static-pod manifest
on the control-plane node. It preserves the service-account issuer
`https://kubernetes.default.svc.cluster.local` and configures both accepted API
audiences: `kubernetes.default.svc` and
`https://kubernetes.default.svc.cluster.local`.

Apply only to the control-plane group during an approved maintenance window:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/install_upgrade-kubernetes.yaml \
  --limit masters --tags kube-apiserver-audience
```

Changing the static-pod manifest causes kubelet to recreate kube-apiserver
automatically; expect a brief control-plane/API interruption. No separate restart
command is normally required. Verify after recovery with standard `kubectl`:

```sh
kubectl get --raw=/readyz
kubectl --namespace hermes-agent auth can-i \
  --as=system:serviceaccount:hermes-agent:hermes-agent get pods
kubectl --namespace hermes-agent get pods
```

## SSH authorization for maintenance

For approval-based SSH agents, approve the application running Ansible with a
bounded 2–8 hour window suited to the expected workflow duration. See the
[owner prerequisites](docs/maintenance/ubuntu-resolute.md#owner-prerequisites-for-every-operation)
for 1Password settings and reauthorization guidance.

## Kubernetes 1.36 patch maintenance

The [TinyDev 1.36.8 alignment runbook](docs/maintenance/kubernetes-1.36-patch-alignment.md)
records the current baseline, control-plane recovery prerequisites, worker order,
operator approval gates and post-stage service, network and storage verification.
Use the unified `playbooks/upgrade-kubernetes-patch.yaml` entrypoint. It runs
all preflight checks and then the control-plane and serial worker stages under
one prior operator approval, stopping on failure. See the runbook for policy,
off-host backup destination, preflight-only and approved apply commands.

## Ubuntu release and Raspberry Pi firmware maintenance

Use the [Ubuntu 26.04.1 LTS and EEPROM runbook](docs/maintenance/ubuntu-resolute.md)
for the unjoined spare rehearsal, worker pilots and owner-led fleet sequence.
The unjoined-host preparation and reconciliation, release and firmware playbooks default to inspection of one explicitly
selected host. Worker mutations require the reviewed owner approval and a
completed normal drain; verify workload and storage recovery before uncordon.

Before the joined release pilots, use the read-only rollout and capacity audits,
`cleanup-ubuntu-worker.yaml` for owner-approved seven-day log/cache cleanup and
conditional native kubelet GC, and `reconcile-ubuntu-stable-sources.yaml` for the
reviewed stable Noble source transition. See the runbook for the exact worker
scopes, approval records, before/after evidence, and interrupted-cleanup recovery.

For fleet preparation after pilot acceptance, run the read-only
`inspect-ubuntu-fleet.yaml` across `masters:workers` to save host/EFI and live
workload/Ceph placement reports. The reviewed `upgrade-ubuntu-fleet.yaml` policy runs
all remaining workers and the separately approved control-plane stage in serial,
stopping on any incomplete recovery or unreviewed outage. See the Ubuntu runbook
for the exact fleet inspect, apply and resume commands.

For the joined ARM64/AMD64 pilot, use the inspect-by-default
`upgrade-ubuntu-joined-worker.yaml` with the reviewed single-worker policy and
owner approval. The Ubuntu runbook records the pilot commands and persistent
phase report/resume inputs.
