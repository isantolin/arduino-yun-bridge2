"""Repository helper tools.

This package is intentionally *not* shipped on the OpenWrt target.
"""

from __future__ import annotations

from pathlib import Path
import sys

_staged = [p for p in sys.path if Path(p).name == "_staged"]
if _staged:
    sys.path[:] = _staged + [p for p in sys.path if Path(p).name != "_staged"]
