#!/usr/bin/env python3
"""Measure local storage capabilities using a bounded fio test file."""

import argparse
import datetime as dt
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile

KUBELET_DIRECTORY = Path("/var/lib/kubelet")
PROFILE = "4k-randrw-70r-qd1-direct-20s-256m-prefilled"
MINIMUM_FREE_BYTES = 5 * 1024**3


def filesystem_identity():
    output = subprocess.check_output(
        [
            "findmnt", "--json", "--output", "SOURCE,TARGET,FSTYPE,UUID",
            "--target", str(KUBELET_DIRECTORY),
        ],
        text=True,
    )
    filesystems = json.loads(output)["filesystems"]
    if len(filesystems) != 1:
        raise ValueError("Could not uniquely identify the kubelet filesystem")
    return filesystems[0]


def summarize(result):
    jobs = result["jobs"]
    if len(jobs) != 1 or jobs[0]["error"] != 0:
        raise ValueError("fio must finish one error-free job")
    job = jobs[0]
    read, write = job["read"], job["write"]
    if read["total_ios"] <= 0 or write["total_ios"] <= 0:
        raise ValueError("Both read and write operations must be measured")
    iops = math.floor(read["iops"] + write["iops"])
    if iops <= 0:
        raise ValueError("Invalid measured IOPS")
    return {
        "mixed_iops": iops,
        "read_iops": read["iops"],
        "write_iops": write["iops"],
        "read_p95_completion_latency_ns": read["clat_ns"]["percentile"]["95.000000"],
        "write_p95_completion_latency_ns": write["clat_ns"]["percentile"]["95.000000"],
    }


def benchmark():
    filesystem = filesystem_identity()
    free_bytes = shutil.disk_usage(KUBELET_DIRECTORY).free
    if free_bytes < MINIMUM_FREE_BYTES:
        raise ValueError("Kubelet filesystem has less than 5 GiB free")
    version = subprocess.check_output(["fio", "--version"], text=True).strip()
    if not version.startswith("fio-"):
        raise ValueError("The installed fio command is not the Flexible I/O Tester")
    with tempfile.TemporaryDirectory(
        dir=KUBELET_DIRECTORY, prefix=".tinydev-fio-"
    ) as directory:
        filename = Path(directory) / "benchmark.bin"
        # Write the complete file before measuring random reads to avoid
        # benchmarking unwritten extents or cached filesystem allocation.
        subprocess.run(
            [
                "fio",
                "--name=tinydev-prefill",
                f"--filename={filename}",
                "--size=256m",
                "--rw=write",
                "--bs=1m",
                "--ioengine=libaio",
                "--iodepth=1",
                "--numjobs=1",
                "--direct=1",
                "--fallocate=none",
                "--end_fsync=1",
            ],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=180,
        )
        output = subprocess.check_output(
            [
                "fio",
                "--name=tinydev-worker-capability",
                f"--filename={filename}",
                "--size=256m",
                "--rw=randrw",
                "--rwmixread=70",
                "--bs=4k",
                "--ioengine=libaio",
                "--iodepth=1",
                "--numjobs=1",
                "--direct=1",
                "--time_based",
                "--runtime=20",
                "--ramp_time=5",
                "--end_fsync=1",
                "--percentile_list=95",
                "--output-format=json",
            ],
            text=True,
            timeout=180,
        )
    return {
        "profile": PROFILE,
        "fio_version": version,
        "sampled_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "filesystem": filesystem,
        "free_bytes_before_test": free_bytes,
        **summarize(json.loads(output)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["inspect", "benchmark"])
    args = parser.parse_args()
    result = filesystem_identity() if args.mode == "inspect" else benchmark()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
