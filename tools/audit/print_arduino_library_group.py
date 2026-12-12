#!/usr/bin/env python3
"""Resolve a named Arduino library group to pinned Library Manager IDs."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "requirements" / "runtime.toml"


def get_group_libraries(data: dict[str, Any], group: str) -> list[str]:
    entries = data.get("arduino_library", [])
    if not isinstance(entries, list):
        raise ValueError("arduino_library must be an array of tables")
    libraries = {
        f'{entry["package"]}@{entry["version"]}'
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("name") == group
        and entry.get("package")
        and entry.get("version")
    }
    return sorted(libraries)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", help="Arduino library group name")
    args = parser.parse_args()
    try:
        data = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        libraries = get_group_libraries(data, args.group)
    except (OSError, tomllib.TOMLDecodeError, ValueError, KeyError) as exc:
        print(f"Arduino library manifest error: {exc}", file=sys.stderr)
        return 2
    if not libraries:
        print(f"Unknown or empty Arduino library group: {args.group}", file=sys.stderr)
        return 2
    print("\n".join(libraries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
