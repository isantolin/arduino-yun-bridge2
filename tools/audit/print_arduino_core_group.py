#!/usr/bin/env python3
"""Resolve a named Arduino core group to pinned package IDs."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "requirements" / "runtime.toml"


def get_group_cores(data: dict[str, Any], group: str) -> list[str]:
    entries = data.get("arduino_core", [])
    if not isinstance(entries, list):
        raise ValueError("arduino_core must be an array of tables")
    cores = {
        f'{entry["package"]}@{entry["version"]}'
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("name") == group
        and entry.get("package")
        and entry.get("version")
    }
    return sorted(cores)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", help="Arduino core group name")
    args = parser.parse_args()
    try:
        data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        cores = get_group_cores(data, args.group)
    except (OSError, tomllib.TOMLDecodeError, ValueError, KeyError) as exc:
        print(f"Arduino core manifest error: {exc}", file=sys.stderr)
        return 2
    if not cores:
        print(f"Unknown or empty Arduino core group: {args.group}", file=sys.stderr)
        return 2
    print("\n".join(cores))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
