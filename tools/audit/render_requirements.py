#!/usr/bin/env python3
"""Render reproducible Python requirement manifests using only the Python standard library."""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "requirements" / "runtime.toml"
OUTPUTS = {
    "runtime": ROOT / "requirements" / "runtime.txt",
    "dev": ROOT / "requirements" / "dev.txt",
    "bootstrap": ROOT / "requirements" / "bootstrap.txt",
    "sdk-build": ROOT / "requirements" / "sdk-build.txt",
    "openwrt": ROOT / "requirements" / "openwrt.txt",
}
BUILD_ONLY = {"jinja2", "xxd", "black"}
SYSTEM_ONLY = {"uci", "ubus"}
PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^]]+\])?==([^;\s]+)$")


def _spec_name(spec: str) -> str:
    match = PIN_RE.fullmatch(spec.strip())
    if not match:
        raise ValueError(f"Dependency must use an exact version pin (name==version): {spec!r}")
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def _unique_specs(entries: list[dict[str, Any]], *, label: str) -> list[str]:
    by_name: dict[str, str] = {}
    for entry in entries:
        spec = str(entry.get("pip", "")).strip()
        if not spec:
            continue
        name = _spec_name(spec)
        previous = by_name.get(name)
        if previous and previous != spec:
            raise ValueError(f"Conflicting {label} pins for {name}: {previous!r} and {spec!r}")
        by_name[name] = spec
    return sorted(by_name.values(), key=str.lower)


def render(data: dict[str, Any]) -> dict[str, str]:
    raw_runtime = data.get("dependency", [])
    raw_dev = data.get("dev_dependency", [])
    if not isinstance(raw_runtime, list) or not isinstance(raw_dev, list):
        raise ValueError("runtime.toml dependency and dev_dependency entries must be arrays")

    runtime = [cast(dict[str, Any], e) for e in cast(list[object], raw_runtime) if isinstance(e, dict)]
    dev = [cast(dict[str, Any], e) for e in cast(list[object], raw_dev) if isinstance(e, dict)]

    runtime_entries = [
        entry
        for entry in runtime
        if entry.get("name") not in BUILD_ONLY
        and entry.get("name") not in SYSTEM_ONLY
        and str(entry.get("pip", "")).strip()
        and entry.get("edge", True)
    ]
    build_only_entries = [entry for entry in runtime if entry.get("name") in BUILD_ONLY]
    dev_entries = [entry for entry in dev if not entry.get("bootstrap", False)] + build_only_entries
    bootstrap_entries = [entry for entry in dev if entry.get("bootstrap", False)]
    sdk_build_entries = [entry for entry in dev if entry.get("sdk_build", False)]
    openwrt_entries = [
        entry for entry in [*runtime, *dev] if entry.get("openwrt") and str(entry.get("pip", "")).strip()
    ]

    return {
        "runtime": "# Generated from requirements/runtime.toml; do not edit.\n"
        + "\n".join(_unique_specs(runtime_entries, label="runtime"))
        + "\n",
        "dev": "# Generated from requirements/runtime.toml; do not edit.\n"
        + "\n".join(_unique_specs(dev_entries, label="development/CI"))
        + "\n",
        "bootstrap": "# Generated from requirements/runtime.toml; do not edit.\n"
        + "\n".join(_unique_specs(bootstrap_entries, label="bootstrap"))
        + "\n",
        "sdk-build": "# Generated from requirements/runtime.toml; do not edit.\n"
        + "\n".join(_unique_specs(sdk_build_entries, label="SDK build"))
        + "\n",
        "openwrt": "# Generated from requirements/runtime.toml; do not edit.\n"
        + "\n".join(_unique_specs(openwrt_entries, label="OpenWrt feeds"))
        + "\n",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if generated manifests are stale")
    args = parser.parse_args()

    try:
        data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        rendered = render(data)
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        print(f"dependency manifest error: {exc}", file=sys.stderr)
        return 2

    stale: list[str] = []
    for name, path in OUTPUTS.items():
        expected = rendered[name]
        actual = path.read_text(encoding="utf-8") if path.exists() else None
        if actual == expected:
            continue
        stale.append(path.relative_to(ROOT).as_posix())
        if not args.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected, encoding="utf-8")

    if args.check and stale:
        print("Generated dependency manifests are stale: " + ", ".join(stale), file=sys.stderr)
        return 1
    if stale:
        print("Generated dependency manifests: " + ", ".join(stale))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
