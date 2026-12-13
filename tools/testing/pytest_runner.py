"""Minimal Bazel entry point executing pytest inside isolated test sandboxes."""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest


def _apply_bazel_sharding(argv: list[str]) -> list[str] | None:
    status_file = os.environ.get("TEST_SHARD_STATUS_FILE")
    if status_file:
        Path(status_file).parent.mkdir(parents=True, exist_ok=True)
        Path(status_file).touch()

    total = int(os.environ.get("TEST_TOTAL_SHARDS") or "0")
    index = int(os.environ.get("TEST_SHARD_INDEX") or "0")
    test_files = [arg for arg in argv if arg.endswith(".py")]
    if total <= 1 or not test_files:
        return argv

    options = [arg for arg in argv if not arg.endswith(".py")]
    selected = [path for i, path in enumerate(test_files) if i % total == index]
    return options + selected if selected else None


def main() -> int:
    staged = [p for p in sys.path if Path(p).name == "_staged"]
    if staged:
        sys.path[:] = staged + [p for p in sys.path if Path(p).name != "_staged"]

    if tmpdir := os.environ.get("TEST_TMPDIR"):
        tmp_path = Path(tmpdir)
        tmp_path.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("HOME", str(tmp_path))
        os.environ.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", str(tmp_path / "hypothesis"))

    args = _apply_bazel_sharding(sys.argv[1:])
    return 0 if args is None else pytest.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
