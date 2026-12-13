"""Unit tests for sync_feed_overlay tool (SIL-2 / Rule 11 / Rule 18)."""

from __future__ import annotations

from pathlib import Path
import tempfile
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
import pytest

from tools.ci import sync_feed_overlay


def test_sync_feed_overlay_creates_valid_symlinks(tmp_path: Path) -> None:
    dest = tmp_path / "feeds"
    sync_feed_overlay.main(dest=dest, clean=True)

    for pkg_name in sync_feed_overlay.MANAGED_PACKAGES:
        target = dest / pkg_name
        assert target.is_symlink()
        assert target.resolve().is_dir()
        assert target.resolve() == (sync_feed_overlay.REPO_ROOT / pkg_name).resolve()


def test_sync_feed_overlay_clean_removes_existing(tmp_path: Path) -> None:
    dest = tmp_path / "feeds"
    dest.mkdir(parents=True)
    stale_file = dest / "mcubridge"
    stale_file.write_text("stale content", encoding="utf-8")

    sync_feed_overlay.main(dest=dest, clean=True)

    assert (dest / "mcubridge").is_symlink()
    assert (dest / "mcubridge").resolve().is_dir()


@settings(max_examples=15)
@given(pkg=st.from_regex(r"non_existent_[a-z0-9]{2,10}", fullmatch=True))
def test_sync_feed_overlay_missing_source_raises(pkg: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "feeds"
        with (
            patch.object(sync_feed_overlay, "MANAGED_PACKAGES", (pkg,)),
            pytest.raises(FileNotFoundError, match="Source directory .* not found"),
        ):
            sync_feed_overlay.main(dest=dest, clean=False)
