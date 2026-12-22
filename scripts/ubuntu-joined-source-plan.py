#!/usr/bin/python3
"""Identify only reviewed TinyDev third-party sources after a Noble/Resolute transition."""

import argparse
import hashlib
import json
import re
from pathlib import Path


def source_specs(arch, gvisor_date):
    """Describe the exact repositories, expected keyrings, and allowed managed paths."""
    return {
        "docker": {
            "uri": "https://download.docker.com/linux/ubuntu",
            "suites": {"noble", "resolute"},
            "suite": "resolute",
            "components": "stable",
            "key": "/etc/apt/keyrings/containerd.asc",
            "arch": arch,
            "canonical": "download_docker_com_linux_ubuntu.sources",
            "paths": {"download_docker_com_linux_ubuntu.list", "download_docker_com_linux_ubuntu.sources"},
        },
        "kubernetes": {
            "uri": "https://pkgs.k8s.io/core:/stable:/v1.36/deb/",
            "suites": {"/"},
            "suite": "/",
            "components": "",
            "key": "/etc/apt/keyrings/k8s.asc",
            "arch": "",
            "canonical": "kubernetes.sources",
            "paths": {"pkgs_k8s_io_core_stable_v1_36_deb.list", "pkgs_k8s_io_core_stable_v1_36_deb.sources", "kubernetes.sources"},
        },
        "gvisor": {
            "uri": "https://storage.googleapis.com/gvisor/releases",
            "suites": {"release", gvisor_date},
            "suite": gvisor_date,
            "components": "main",
            "key": "/etc/apt/keyrings/gvisor.asc",
            "arch": arch,
            "canonical": "gvisor.sources",
            "paths": {"gvisor.list", "gvisor.sources"},
        },
    }


def canonical(spec):
    lines = ["Types: deb", f"URIs: {spec['uri']}", f"Suites: {spec['suite']}"]
    if spec["components"]:
        lines.append(f"Components: {spec['components']}")
    if spec["arch"]:
        lines.append(f"Architectures: {spec['arch']}")
    lines.append(f"Signed-By: {spec['key']}")
    return "\n".join(lines) + "\n"


def validate_list(text, spec):
    """Accept one known deb line with an optional release-upgrader comment."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            line = line[1:].strip()
            if not line.startswith("deb "):
                continue
        line = re.sub(r"\s+#\s*disabled on upgrade to resolute\s*$", "", line)
        lines.append(line)
    options = f"signed-by={spec['key']}"
    if spec["arch"]:
        options = f"arch={spec['arch']} {options}"
    allowed = {
        " ".join(f"deb [{options}] {spec['uri']} {suite} {spec['components']}".split())
        for suite in spec["suites"]
    }
    return len(lines) == 1 and " ".join(lines[0].split()) in allowed


def validate_deb822(text, spec):
    """Accept a single reviewed stanza, including Enabled: no after the upgrade."""
    fields = {}
    saw_blank = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            continue
        if not line:
            saw_blank = bool(fields)
            continue
        if saw_blank or ":" not in line:
            return False
        key, value = line.split(":", 1)
        if key in fields:
            return False
        fields[key] = value.strip()
    return (
        set(fields) <= {"Types", "URIs", "Suites", "Components", "Architectures", "Signed-By", "Enabled"}
        and fields.get("Types") == "deb"
        and fields.get("URIs") == spec["uri"]
        and fields.get("Suites") in spec["suites"]
        and fields.get("Components", "") == spec["components"]
        and fields.get("Architectures", "") in ({spec["arch"]} if spec["arch"] else {""})
        and fields.get("Signed-By") == spec["key"]
        and fields.get("Enabled", "yes") in {"yes", "no"}
    )


def plan(root, arch, gvisor_date):
    if gvisor_date is not None and not re.fullmatch(r"[0-9]{8}", gvisor_date):
        raise ValueError("Require a reviewed gVisor release date")
    specs = source_specs(arch, gvisor_date)
    # The master has no gVisor repository or package. Refuse an unexpected one.
    if gvisor_date is None:
        specs.pop("gvisor")
    apt = root / "etc/apt"
    source_dir = apt / "sources.list.d"
    files = sorted(source_dir.glob("*.list")) + sorted(source_dir.glob("*.sources"))
    main = apt / "sources.list"
    if main.exists():
        files.append(main)
    changes = []
    for path in files:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        if gvisor_date is None and (path.name in {"gvisor.list", "gvisor.sources"} or "storage.googleapis.com/gvisor/releases" in text):
            raise ValueError(f"Unexpected gVisor repository on control plane: {path}")
        # Recognize unexpected versions of our owned repositories as well as exact definitions.
        matches = [spec for spec in specs.values() if spec["uri"].split(":/stable:")[0] in text]
        named = [spec for spec in specs.values() if path.name in spec["paths"]]
        if not matches and not named:
            continue
        if len(matches) != 1 or len(named) != 1 or matches[0] is not named[0] or path.parent != source_dir:
            raise ValueError(f"Unexpected or competing third-party definition in {path}")
        spec = named[0]
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Refuse non-regular managed source {path}")
        validator = validate_list if path.suffix == ".list" else validate_deb822
        if not validator(text, spec):
            raise ValueError(f"Unexpected source content in {path}")
        if path.name == spec["canonical"] and text == canonical(spec):
            continue
        changes.append({"path": f"/etc/apt/sources.list.d/{path.name}", "sha256": hashlib.sha256(raw).hexdigest()})
    return {"previous_sources": changes, "desired_sources": [
        {"path": f"/etc/apt/sources.list.d/{spec['canonical']}", "content": canonical(spec)}
        for spec in specs.values()
    ]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=["arm64", "amd64"], required=True)
    gvisor = parser.add_mutually_exclusive_group(required=True)
    gvisor.add_argument("--gvisor-date")
    gvisor.add_argument("--no-gvisor", action="store_true")
    parser.add_argument("--root", type=Path, default=Path("/"))
    args = parser.parse_args()
    try:
        print(json.dumps(plan(args.root, args.arch, args.gvisor_date)))
    except (ValueError, OSError, UnicodeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
