#!/usr/bin/env python3
"""Compare a bundled Pigweed tokenizer CSV with the database extracted from firmware."""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from pathlib import Path


def read_entries(paths: list[Path]) -> Counter[tuple[int, str, str, str]]:
    """Read one or more CSVs or directory databases, preserving duplicate rows."""
    entries: Counter[tuple[int, str, str, str]] = Counter()
    for path in paths:
        csv_paths = sorted(path.rglob("*.pw_tokenizer.csv")) if path.is_dir() else [path]
        if not csv_paths:
            raise FileNotFoundError(f"No *.pw_tokenizer.csv files found in {path}")
        for csv_path in csv_paths:
            with csv_path.open("r", encoding="utf-8", newline="") as stream:
                for line_number, row in enumerate(csv.reader(stream), start=1):
                    if not row:
                        continue
                    if len(row) != 4:
                        raise ValueError(f"{csv_path}:{line_number}: expected 4 CSV columns, found {len(row)}")
                    token = int(row[0].strip(), 16)
                    entries[(token, row[1].strip(), row[2], row[3])] += 1
    return entries


def main() -> int:
    if workspace := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(workspace)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundled", type=Path, required=True)
    parser.add_argument("--firmware", type=Path, nargs="+", required=True)
    args = parser.parse_args()

    bundled = read_entries([args.bundled])
    firmware = read_entries(args.firmware)
    if bundled == firmware:
        print(f"Pigweed token database matches firmware ELF ({sum(firmware.values())} entries).")
        return 0

    missing = firmware - bundled
    extra = bundled - firmware
    print("::error::Bundled Pigweed token database differs from the firmware ELF.")
    for (token, flags, domain, message), count in missing.most_common(20):
        print(f"Missing {token:08x} flags={flags!r} domain={domain!r} message={message!r} count={count}")
    for (token, flags, domain, message), count in extra.most_common(20):
        print(f"Extra {token:08x} flags={flags!r} domain={domain!r} message={message!r} count={count}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
