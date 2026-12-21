#!/usr/bin/python3
"""Recheck age, file type and open handles for reviewed rotated log archives."""

import argparse
import json
import os
import stat
import subprocess
import time


def inspect(paths, retained_days):
    cutoff = time.time() - retained_days * 86400
    result = {"unopened": [], "open": [], "skipped": [], "errors": []}
    for path in paths:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            result["skipped"].append({"path": path, "reason": "missing"})
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
            result["skipped"].append({"path": path, "reason": "not regular or no longer older than retention"})
            continue
        probe = subprocess.run(["fuser", path], capture_output=True, text=True, check=False)
        if probe.returncode == 0:
            result["open"].append(path)
        elif probe.returncode == 1 and not probe.stderr.strip():
            result["unopened"].append({"path": path, "bytes": info.st_size})
        elif not os.path.exists(path):
            result["skipped"].append({"path": path, "reason": "missing during inspection"})
        else:
            result["errors"].append({"path": path, "rc": probe.returncode, "stderr": probe.stderr.strip()})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", type=json.loads, required=True)
    parser.add_argument("--retained-days", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(inspect(args.paths, args.retained_days)))


if __name__ == "__main__":
    main()
