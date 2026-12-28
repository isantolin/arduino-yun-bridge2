"""Regression tests for non-destructive LMDB failure handling."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import lmdb
import pytest
from pytest_mock import MockerFixture

from mcubridge.state.storage import (
    LmdbCache,
    LmdbCorruptionError,
    LmdbDeque,
    LmdbInvalidDatabaseError,
    LmdbStorageError,
    LmdbStorageUnavailableError,
    vacuum_lmdb_env,
)


def test_invalid_database_is_reported_and_preserved(tmp_path: Path) -> None:
    """An invalid LMDB file is not quarantined or overwritten."""
    db_file = tmp_path / "invalid.db"
    original_db = b"NOT A VALID LMDB FILE"
    db_file.write_bytes(original_db)

    with pytest.raises(LmdbInvalidDatabaseError):
        LmdbDeque(str(db_file), maxlen=8)

    assert db_file.read_bytes() == original_db


def test_invalid_database_and_lock_files_are_not_quarantined(tmp_path: Path) -> None:
    """Invalid or incompatible formats are preserved for manual inspection."""
    db_file = tmp_path / "invalid_with_lock.db"
    lock_file = Path(f"{db_file}-lock")
    original_db = b"invalid database contents"
    original_lock = b"lock file contents"
    db_file.write_bytes(original_db)
    lock_file.write_bytes(original_lock)

    with (
        patch("lmdb.open", side_effect=lmdb.InvalidError("not an LMDB environment")) as open_mock,
        pytest.raises(LmdbInvalidDatabaseError),
    ):
        LmdbDeque(str(db_file))

    assert open_mock.call_count == 1
    assert db_file.read_bytes() == original_db
    assert lock_file.read_bytes() == original_lock


def test_confirmed_corruption_is_quarantined_and_startup_fails_closed(tmp_path: Path) -> None:
    """Typed corruption quarantines both files and refuses to create a misleading empty store."""
    db_file = tmp_path / "corrupted.db"
    lock_file = Path(f"{db_file}-lock")
    db_file.write_bytes(b"corrupted database bytes")
    lock_file.write_bytes(b"stale lock bytes")

    with (
        patch("lmdb.open", side_effect=lmdb.CorruptedError("page has the wrong type")) as open_mock,
        pytest.raises(LmdbCorruptionError, match="files were quarantined"),
    ):
        LmdbCache(str(db_file))

    assert open_mock.call_count == 1
    quarantined_data = list(tmp_path.glob("corrupted.db.corrupt.*"))
    quarantined_lock = list(tmp_path.glob("corrupted.db-lock.corrupt.*"))
    assert len(quarantined_data) == 1
    assert len(quarantined_lock) == 1
    assert quarantined_data[0].read_bytes() == b"corrupted database bytes"
    assert quarantined_lock[0].read_bytes() == b"stale lock bytes"
    assert not db_file.exists()
    assert not lock_file.exists()


def test_corruption_found_during_queue_metadata_check_is_quarantined(tmp_path: Path) -> None:
    """A typed corruption error from the initial queue metadata transaction is also fail-closed."""
    db_file = tmp_path / "queue_corrupted.db"
    db_file.write_bytes(b"corrupted queue bytes")
    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()
    mock_env.begin.side_effect = lmdb.CorruptedError("damaged page")

    with (
        patch("lmdb.open", return_value=mock_env),
        pytest.raises(LmdbCorruptionError, match="metadata is corrupted"),
    ):
        LmdbDeque(str(db_file))

    assert list(tmp_path.glob("queue_corrupted.db.corrupt.*"))[0].read_bytes() == b"corrupted queue bytes"


def test_transient_open_failure_retries_without_deleting_files(tmp_path: Path) -> None:
    """A transient OS error retries once and leaves existing files untouched."""
    db_file = tmp_path / "retry.db"
    original = b"existing database"
    db_file.write_bytes(original)
    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()

    with patch("lmdb.open", side_effect=[OSError("temporarily unavailable"), mock_env]) as open_mock:
        cache = LmdbCache(str(db_file))

    assert open_mock.call_count == 2
    assert cache.env is mock_env
    assert db_file.read_bytes() == original
    cache.close_sync()


def test_ambiguous_lmdb_error_retries_without_deleting_database(tmp_path: Path) -> None:
    """Generic LMDB errors are not assumed to mean corruption."""
    db_file = tmp_path / "ambiguous.db"
    original = b"existing database"
    db_file.write_bytes(original)
    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()

    with patch("lmdb.open", side_effect=[lmdb.Error("resource busy"), mock_env]) as open_mock:
        cache = LmdbCache(str(db_file))

    assert open_mock.call_count == 2
    assert cache.env is mock_env
    assert db_file.read_bytes() == original
    cache.close_sync()


def test_repeated_transient_open_failure_raises_and_preserves_file(tmp_path: Path) -> None:
    db_file = tmp_path / "unavailable.db"
    original = b"database contents"
    db_file.write_bytes(original)

    with (
        patch("lmdb.open", side_effect=OSError("storage unavailable")) as open_mock,
        pytest.raises(LmdbStorageError),
    ):
        LmdbCache(str(db_file))

    assert open_mock.call_count == 2
    assert db_file.read_bytes() == original


async def test_closed_cache_operations_raise_instead_of_returning_defaults(tmp_path: Path) -> None:
    cache = LmdbCache(str(tmp_path / "closed.db"))
    await cache.set("before-close", b"value")
    await cache.close()

    with pytest.raises(LmdbStorageUnavailableError):
        await cache.set("after-close", b"ignored")
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.get("after-close", b"default")
    with pytest.raises(LmdbStorageUnavailableError):
        len(cache)
    with pytest.raises(LmdbStorageUnavailableError):
        assert "before-close" in cache

    await cache.close()


async def test_cache_read_errors_are_not_reported_as_missing_keys(tmp_path: Path) -> None:
    cache = LmdbCache(str(tmp_path / "read-error.db"))
    try:
        mock_env = MagicMock()
        mock_env.begin.side_effect = lmdb.Error("read failed")
        cache.env = mock_env
        cache.db = MagicMock()
        with pytest.raises(LmdbStorageError, match="get failed"):
            await cache.get("key", b"default")
    finally:
        await cache.close()


async def test_cache_write_errors_are_not_reported_as_success(tmp_path: Path) -> None:
    cache = LmdbCache(str(tmp_path / "write-error.db"))
    try:
        mock_env = MagicMock()
        mock_env.begin.side_effect = lmdb.Error("write failed")
        cache.env = mock_env
        cache.db = MagicMock()
        with pytest.raises(LmdbStorageError, match="set failed"):
            await cache.set("key", b"value")
    finally:
        await cache.close()


async def test_deque_unavailable_environment_rejects_all_persistent_operations() -> None:
    deque = LmdbDeque(":memory:")
    deque.is_mem = False
    deque.env = None
    deque.db = None

    with pytest.raises(LmdbStorageUnavailableError):
        await deque.append(b"discarded")
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.popleft()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.peek()
    with pytest.raises(LmdbStorageUnavailableError):
        len(deque)
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.clear()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.vacuum()
    await deque.close()


async def test_vacuum_reopens_environment_when_replace_fails_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If replacing the compacted file fails after env.close(), the old database is reopened."""
    db_file = tmp_path / "vacuum_fail.db"
    compact_file = Path(f"{db_file}.compact")
    deque = LmdbDeque(str(db_file), maxlen=8)
    try:
        await deque.append(b"entry-1")

        def fail_replace(self: Path, target: Path) -> Path:
            raise OSError(f"Simulated rename failure: {self} -> {target}")

        monkeypatch.setattr(Path, "replace", fail_replace)
        await deque.vacuum()

        assert not compact_file.exists()
        assert deque.env is not None
        assert len(deque) == 1
        assert await deque.peek() == b"entry-1"
        await deque.append(b"entry-2")
        assert await deque.popleft() == b"entry-1"
        assert await deque.popleft() == b"entry-2"
    finally:
        await deque.close()


def test_vacuum_reopen_failure_is_propagated(tmp_path: Path, mocker: MockerFixture) -> None:
    db_file = tmp_path / "reopen_fail.db"
    mock_env = MagicMock()

    def write_compact(dest: str, *, compact: bool = False) -> None:
        _ = compact
        Path(dest).write_bytes(b"compacted")

    mock_env.copy.side_effect = write_compact
    mock_logger = mocker.patch("mcubridge.state.storage.logger")

    def fail_reopen() -> None:
        raise lmdb.Error("reopen failed")

    with pytest.raises(LmdbStorageError, match="reopen after vacuum failed"):
        vacuum_lmdb_env(str(db_file), "deque.db", mock_env, fail_reopen)

    mock_env.close.assert_called_once()
    mock_logger.error.assert_called_once()
