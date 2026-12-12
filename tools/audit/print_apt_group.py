#!/usr/bin/env python3
"""Print one CI APT package group declared in requirements/runtime.toml."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "requirements" / "runtime.toml"


def get_group_packages(data: dict[str, Any], group: str) -> list[str]:
    entries = data.get("system_dependency", [])
    if not isinstance(entries, list):
        raise ValueError("system_dependency must be an array of tables")
    packages = {
        str(entry["apt"]).strip()
        for entry in entries
        if isinstance(entry, dict)
        and group in entry.get("groups", [])
        and str(entry.get("apt", "")).strip()
    }
    return sorted(packages)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", help="CI APT package group name")
    args = parser.parse_args()
    try:
        data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        packages = get_group_packages(data, args.group)
    except (OSError, tomllib.TOMLDecodeError, ValueError, KeyError) as exc:
        print(f"CI APT manifest error: {exc}", file=sys.stderr)
        return 2
    if not packages:
        print(f"Unknown or empty CI APT package group: {args.group}", file=sys.stderr)
        return 2
    print("\n".join(packages))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
