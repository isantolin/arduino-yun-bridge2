#!/usr/bin/env python3
"""Resolve named dependency groups from requirements/runtime.toml."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "requirements" / "runtime.toml"

_GROUPS = {
    "apt": ("system_dependency", "apt", "groups"),
    "arduino-core": ("arduino_core", "package", "name"),
    "arduino-library": ("arduino_library", "package", "name"),
}


def get_group_values(data: dict[str, Any], kind: str, group: str) -> list[str]:
    """Return sorted, unique package identifiers for a manifest group."""
    if kind not in _GROUPS:
        raise ValueError(f"Unknown manifest group type: {kind}")
    table, value_key, group_key = _GROUPS[kind]
    raw_entries = data.get(table, [])
    if not isinstance(raw_entries, list):
        raise ValueError(f"{table} must be an array of tables")

    values: set[str] = set()
    for raw_entry in cast(list[object], raw_entries):
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        if kind == "apt":
            raw_groups = entry.get(group_key, [])
            matches = isinstance(raw_groups, list) and group in cast(list[object], raw_groups)
            value = str(entry.get(value_key, "")).strip()
        else:
            matches = entry.get(group_key) == group
            package = str(entry.get(value_key, "")).strip()
            version = str(entry.get("version", "")).strip()
            value = f"{package}@{version}" if package and version else ""
        if matches and value:
            values.add(value)
    return sorted(values)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=tuple(_GROUPS), help="Manifest group type")
    parser.add_argument("group", help="Group name declared in runtime.toml")
    args = parser.parse_args()
    try:
        data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        values = get_group_values(data, args.kind, args.group)
    except (OSError, tomllib.TOMLDecodeError, ValueError, KeyError) as exc:
        print(f"{args.kind} manifest error: {exc}", file=sys.stderr)
        return 2
    if not values:
        print(f"Unknown or empty {args.kind} manifest group: {args.group}", file=sys.stderr)
        return 2
    print("\n".join(values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
