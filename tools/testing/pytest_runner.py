"""Minimal Bazel entry point executing pytest inside isolated test sandboxes."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


def _apply_bazel_sharding(argv: list[str]) -> list[str] | None:
    status_file = os.environ.get("TEST_SHARD_STATUS_FILE")
    if status_file:
        Path(status_file).parent.mkdir(parents=True, exist_ok=True)
        Path(status_file).touch()

    total_str = os.environ.get("TEST_TOTAL_SHARDS")
    index_str = os.environ.get("TEST_SHARD_INDEX")
    if not total_str or not index_str:
        return argv

    total = int(total_str)
    index = int(index_str)
    if total <= 1:
        return argv

    test_files = [arg for arg in argv if arg.endswith(".py")]
    if not test_files:
        return argv
    options = [arg for arg in argv if not arg.endswith(".py")]
    selected = [path for i, path in enumerate(test_files) if i % total == index]
    if not selected:
        return None
    return options + selected


def main() -> int:
    # Put Bazel-staged Python package roots (e.g. *_staged) before workspace
    # directories so generated files sit inside regular Python packages and do
    # not get shadowed by PEP 420 namespace folders on sys.path.
    staged = [p for p in sys.path if Path(p).name == "_staged"]
    if staged:
        rest = [p for p in sys.path if Path(p).name != "_staged"]
        sys.path[:] = staged + rest

    tmpdir = os.environ.get("TEST_TMPDIR")
    if tmpdir:
        tmp_path = Path(tmpdir)
        tmp_path.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("HOME", str(tmp_path))
        os.environ.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", str(tmp_path / "hypothesis"))

    args = _apply_bazel_sharding(sys.argv[1:])
    if args is None:
        return 0
    return pytest.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
