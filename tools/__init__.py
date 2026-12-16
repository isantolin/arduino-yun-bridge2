"""Repository helper tools.

This package is intentionally *not* shipped on the OpenWrt target.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

_staged = [p for p in sys.path if Path(p).name == "_staged"]
if _staged:
    sys.path[:] = _staged + [p for p in sys.path if Path(p).name != "_staged"]


def workspace_root(fallback_file: str | Path, *, parents: int = 2) -> Path:
    """Resolve the repository root under Bazel (`BUILD_WORKSPACE_DIRECTORY`) or local checkout."""
    workspace = os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    return Path(workspace) if workspace else Path(fallback_file).resolve().parents[parents]
