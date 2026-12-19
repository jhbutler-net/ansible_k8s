# Worker capability labels

Applications can select workers by measured capabilities independently of
CPU architecture or hostname. Kubernetes schedules CPU, memory and local
ephemeral-storage **requests** against allocatable capacity. It does not
schedule native disk IOPS requests. Use a node affinity expression with
the reviewed storage capability label when a workload needs faster local
storage.

## Labels and measurement

| Label | Definition |
| --- | --- |
| `tinydev.build/allocatable-memory-mib` | Kubernetes node allocatable memory, rounded down to MiB. This measures configured capacity, not instantaneous available memory. |
| `tinydev.build/kubelet-randrw-iops` | Integer combined random read and write IOPS from fio on a prefilled test file in the filesystem containing `/var/lib/kubelet`. |

All nodes use the same profile: 256 MiB test file, 4 KiB blocks, 70% reads,
30% writes, direct I/O, one job and queue depth one, five-second ramp and
20-second measurement. fio reports read and write IOPS plus p95 completion
latency in nanoseconds. This characterizes a local mixed workload, not
Ceph volumes or peak device throughput.

## Measure

From the Ansible repository root, using the owner's SSH access, select a
maintenance window. Benchmark one worker at a time. Each worker must be
Ready and schedulable and have at least 5 GiB available on its kubelet
filesystem. fio writes to a private 256 MiB temporary file and removes the
directory on normal completion or failure. The benchmark can add storage
latency while running, so avoid concurrent maintenance or storage recovery.

Use a fresh private absolute directory for the report files:

```sh
report="$PWD/.ansible/worker-capabilities-$(date +%Y%m%d-%H%M%S)"
uv run ansible-playbook -i cluster.yaml playbooks/measure-worker-capabilities.yaml -e "jb_capability_report_dir=$report" -e jb_capability_install_fio=true
```

The explicit install option uses Ubuntu's fio package if missing; omit it
if fio is already installed on every selected worker. Optionally use
`--limit k8s-worker5` to validate the procedure on one node before measuring
the full cluster, keeping the same report directory to fill the per-node
reports. A failed benchmark or unreachable node is not eligible for a new
label until it is successfully measured.

Expected output is one JSON file per successful worker, containing its
Kubernetes UID, allocatable memory, filesystem identity, benchmark profile,
timestamp and numeric results. Review the reports together before labeling.
Do not infer storage capability from CPU architecture, marketing IOPS or
the capacity of a device. Repeat the measurement after a storage or
filesystem change and whenever a workload requires a fresher baseline.

## Publish the reviewed labels

From the same working directory and terminal with the reviewed report path:

```sh
uv run ansible-playbook -i cluster.yaml playbooks/label-worker-capabilities.yaml -e "jb_capability_report_dir=$report"
kubectl get nodes -L tinydev.build/allocatable-memory-mib,tinydev.build/kubelet-randrw-iops
```

The playbook verifies the node UID, allocatable memory, kubelet filesystem
identity and benchmark profile for all selected workers before applying
labels. Missing or inconsistent reports stop the run. The label operation
is repeatable and only writes these two node labels; it then reads them back.

The workload owner chooses the actual thresholds after comparing the
measured reports and workload requirements. For example, a minimum of
4096 MiB allocatable is expressed as a numeric node affinity `Gt` value of
`4095`. To require a measured storage floor, use another numeric `Gt`
expression against `tinydev.build/kubelet-randrw-iops` with a reviewed
threshold minus one. The expressions belong in the same node selector term.
Set CPU, memory and ephemeral-storage requests according to the workload's
observed needs to avoid scheduling onto a node without sufficient remaining
capacity.

References: [Kubernetes v1.36 node affinity](https://v1-36.docs.kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/),
[fio options](https://fio.readthedocs.io/en/latest/fio_doc.html).
