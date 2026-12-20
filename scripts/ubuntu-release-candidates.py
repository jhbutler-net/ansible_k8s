#!/usr/bin/python3
"""Report Noble release-upgrader blockers; optionally test temporary APT pins."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

import apt
import apt_pkg

PREFERENCE_NAME = "99-tinydev-release-pins.pref"


def inspect_cache(pins):
    cache = apt.Cache()
    upgradable = []
    for package in cache:
        if not package.is_upgradable:
            continue
        upgradable.append(
            {
                "package": package.name,
                "installed": package.installed.version,
                "candidate": package.candidate.version,
                "phased": "Phased-Update-Percentage" in package.candidate.record,
            }
        )
    return {
        "blocking": [item for item in upgradable if not item["phased"]],
        "phased": [item for item in upgradable if item["phased"]],
        "candidates": {name: cache[name].candidate.version for name in pins},
    }


def simulate_pins(pins, preference_text):
    """Retain existing preferences and add the reviewed pins to a scratch directory."""
    original = Path(apt_pkg.config.find_dir("Dir::Etc::preferencesparts"))
    with tempfile.TemporaryDirectory(prefix="tinydev-release-prefs-") as scratch:
        preferences = Path(scratch)
        if original.is_dir():
            shutil.copytree(original, preferences, dirs_exist_ok=True)
        preference = preferences / PREFERENCE_NAME
        preference.write_text(preference_text, encoding="utf-8")
        apt_pkg.config.set("Dir::Etc::preferencesparts", str(preferences))
        return inspect_cache(pins)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pins", type=json.loads, default={})
    parser.add_argument("--simulate", action="store_true")
    args = parser.parse_args()
    pins = args.pins
    result = {"current": inspect_cache(pins)}
    if args.simulate:
        preference_text = "".join(
            f"Package: {name}\nPin: version {version}\nPin-Priority: 999\n\n"
            for name, version in pins.items()
        )
        result["simulated"] = simulate_pins(pins, preference_text)
        result["preferences"] = preference_text
    print(json.dumps(result))


if __name__ == "__main__":
    main()
