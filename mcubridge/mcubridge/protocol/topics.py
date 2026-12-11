"""Canonical topic path normalization shared by the daemon and clients."""

from __future__ import annotations

import posixpath


def topic_path(prefix: str, *segments: str | int) -> str:
    """Build a normalized slash-separated topic path."""
    parts = [str(segment).strip("/") for segment in (prefix, *segments)]
    parts = [part for part in parts if part]
    return posixpath.join(*parts) if parts else ""
