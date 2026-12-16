"""Hermetic Bazel test wrapper for OpenWrt LuCI asset and JS validation."""

from __future__ import annotations

from pathlib import Path
import sys

from tools.audit.validate_luci import validate_luci_app


def _resolve_repo_root() -> Path:
    cwd = Path.cwd()
    if (cwd / "luci-app-mcubridge").is_dir():
        return cwd
    return Path(__file__).resolve().parents[1]


def main() -> int:
    return validate_luci_app(root_dir=_resolve_repo_root())


if __name__ == "__main__":
    sys.exit(main())
