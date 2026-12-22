#!/usr/bin/env python3
"""Inspect UEFI boot and GRUB package state without changing the host."""

import json
import os
import re
from pathlib import Path
import subprocess


def command(*argv):
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, check=False,
            env={**os.environ, "LC_ALL": "C"}, timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"rc": None, "stdout": "", "stderr": str(error)}
    return {"rc": result.returncode, "stdout": result.stdout.strip(), "stderr": result.stderr.strip()}


ESP_PARTTYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"


def partitions(devices):
    for device in devices:
        if device.get("type") == "part":
            yield device
        yield from partitions(device.get("children", []))


def boot_partition(entries):
    current = re.search(r"^BootCurrent:\s*([0-9a-fA-F]{4})", entries, re.MULTILINE)
    if current:
        entry = re.search(rf"^Boot{current.group(1)}\*?\s+.*?HD\(\d+,GPT,([0-9a-fA-F-]+),", entries, re.MULTILINE)
        if entry:
            return entry.group(1).lower()
    return ""


def debconf_devices(output, question):
    value = next((line.split(":", 1)[1].strip() for line in output.splitlines()
                  if f"{question}:" in line), "")
    return [device.strip() for device in value.split(",") if device.strip()]


def inspect():
    devices = command("lsblk", "--json", "--paths", "--bytes", "--output",
                      "NAME,TYPE,FSTYPE,PARTTYPE,PARTUUID,UUID,PKNAME,MOUNTPOINTS,SIZE")
    mounted = command("findmnt", "--json", "--mountpoint", "/boot/efi", "--output", "SOURCE,TARGET,FSTYPE,OPTIONS")
    esp_source = ""
    if mounted["rc"] == 0:
        esp_source = json.loads(mounted["stdout"])["filesystems"][0]["source"]
    esp_paths = []
    if esp_source:
        for path in sorted(Path("/dev/disk/by-id").glob("*")):
            if path.exists() and path.resolve() == Path(esp_source).resolve():
                esp_paths.append(str(path))
    block_devices = json.loads(devices["stdout"]) if devices["rc"] == 0 else devices
    esp_partition = next((part for part in partitions(block_devices.get("blockdevices", []))
                          if esp_source and Path(part["name"]).resolve() == Path(esp_source).resolve()), {})
    boot_entries = command("efibootmgr", "-v")
    fstab = command("findmnt", "--fstab", "--evaluate", "--json", "--mountpoint", "/boot/efi",
                    "--output", "SOURCE,TARGET,FSTYPE,OPTIONS")
    fstab_sources = []
    if fstab["rc"] == 0:
        fstab_sources = [str(Path(entry["source"]).resolve()) for entry in json.loads(fstab["stdout"])["filesystems"]]
    package_states = command("dpkg-query", "-W", "-f=${db:Status-Abbrev}\t${binary:Package}\n")
    pending = []
    if package_states["rc"] == 0:
        for line in package_states["stdout"].splitlines():
            status, name = line.split("\t", 1)
            if status[0] in "ih" and status[1] != "i":
                pending.append(name)
    grub_config = Path("/boot/grub/grub.cfg")
    grub_kernel_entries = []
    if grub_config.is_file():
        grub_kernel_entries = [line.strip() for line in grub_config.read_text(errors="replace").splitlines()
                               if re.search(r"^\s*(linux|initrd)\s+.*(?:vmlinuz|initrd\.img)-7\.", line)]
    debconf = command("debconf-show", "grub-efi-amd64")
    selected = debconf_devices(debconf["stdout"], "grub-efi/install_devices")
    changed_selection = debconf_devices(debconf["stdout"], "grub-efi/install_devices_disks_changed")
    packages = command("dpkg-query", "-W", "-f=${db:Status-Abbrev} ${Package} ${Version}\\n",
                       "grub-efi-amd64", "grub-efi-amd64-signed", "shim-signed", "grub-common", "grub2-common",
                       "linux-image-7.*", "kubeadm", "kubectl", "kubelet", "containerd.io", "runsc")
    report = {
        "hostname": command("hostname"),
        "kernel": command("uname", "-r"),
        "uefi_booted": Path("/sys/firmware/efi").is_dir(),
        "devices": block_devices,
        "esp_mount": json.loads(mounted["stdout"]) if mounted["rc"] == 0 else mounted,
        "esp_source": esp_source,
        "esp_partition": esp_partition,
        "boot_current_partuuid": boot_partition(boot_entries["stdout"]),
        "esp_by_id": esp_paths,
        "esp_fstab": fstab,
        "esp_fstab_sources": fstab_sources,
        "firmware_boot_entries": boot_entries,
        "secure_boot": command("mokutil", "--sb-state"),
        "grub_debconf": debconf,
        "grub_install_devices": [{"path": value, "exists": Path(value).exists(),
                                  "resolved": str(Path(value).resolve())} for value in selected],
        "grub_install_devices_disks_changed": changed_selection,
        "packages": packages,
        "package_state_query_rc": package_states["rc"],
        "pending_packages": pending,
        "holds": command("apt-mark", "showhold"),
        "dpkg_audit": command("dpkg", "--audit"),
        "boot_partition": command("findmnt", "--json", "--target", "/boot", "--output", "SOURCE,TARGET,FSTYPE,UUID"),
        "grub_config_check": command("grub-script-check", "/boot/grub/grub.cfg"),
        "grub_kernel_entries": grub_kernel_entries,
        "package_locks": command("fuser", "/var/lib/dpkg/lock", "/var/lib/dpkg/lock-frontend"),
        "apt_repair_simulation": command("apt-get", "-s", "-f", "install"),
        "boot_files": [str(path) for pattern in ("vmlinuz-*", "initrd.img-*") for path in sorted(Path("/boot").glob(pattern))],
        "esp_ubuntu_files": [str(path) for path in sorted(Path("/boot/efi/EFI/ubuntu").glob("*"))
                             if path.is_file() and path.stat().st_size > 0] if esp_source else [],
    }
    report["preflight_errors"] = preflight_errors(report)
    return report


def preflight_errors(report):
    """Hold an AMD64 transition when the configured EFI installation target is stale."""
    if not report["uefi_booted"]:
        if report["grub_install_devices"] or report["esp_source"]:
            return ["EFI configuration exists on a host not currently booted in UEFI mode; review boot mode."]
        return []
    errors = []
    esp = report["esp_partition"]
    if not esp or esp.get("fstype") != "vfat" or (esp.get("parttype") or "").lower() != ESP_PARTTYPE:
        errors.append("The mounted /boot/efi source is not a verified GPT EFI System Partition.")
    if report["grub_debconf"]["rc"] != 0 or not report["grub_install_devices"]:
        errors.append("GRUB EFI installation-device selection is missing or unreadable.")
    available = {str(Path(part["name"]).resolve()): part for part in partitions(report["devices"].get("blockdevices", []))}
    for device in report["grub_install_devices"]:
        partition = available.get(device["resolved"], {})
        if not device["exists"] or partition.get("fstype") != "vfat" or (partition.get("parttype") or "").lower() != ESP_PARTTYPE:
            errors.append(f"Invalid GRUB EFI installation device: {device['path']}")
    if esp and not any(device["resolved"] == str(Path(esp["name"]).resolve()) for device in report["grub_install_devices"]):
        errors.append("The mounted EFI partition is absent from the GRUB installation selection.")
    return errors


if __name__ == "__main__":
    print(json.dumps(inspect(), indent=2))
