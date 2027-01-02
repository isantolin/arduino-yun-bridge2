"""Tests for LMDB database recreation on corruption and error handling."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import lmdb
import asyncio
import tempfile
from hypothesis import given, settings, strategies as st
import pytest
from mcubridge.state.storage import (
    LmdbCache,
    LmdbDeque,
    LmdbInvalidDatabaseError,
    LmdbStorageError,
    LmdbStorageUnavailableError,
    vacuum_lmdb_env,
)
from pytest_mock import MockerFixture
import os
import time
from collections.abc import Callable, Iterator
import anyio.to_thread
import mcubridge.state.status as status_mod
import mcubridge.state.storage as storage_mod
from mcubridge.config.settings import RuntimeConfig
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.state.status import status_writer, write_status_file


async def test_lmdb_cache_retries_ambiguous_error_without_deleting_files(tmp_path: Path, mocker: MockerFixture) -> None:
    db_path = tmp_path / "cache_test.db"
    original = b"existing database bytes"
    db_path.write_bytes(original)
    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()
    mock_open = mocker.patch("lmdb.open", side_effect=[lmdb.Error("resource busy"), mock_env])
    mock_logger = mocker.patch("mcubridge.state.storage.logger")

    cache = LmdbCache(str(db_path))
    assert cache.env is mock_env
    assert mock_open.call_count == 2
    assert db_path.read_bytes() == original
    mock_logger.warning.assert_any_call(
        "LMDB open failed with an ambiguous or transient error; retrying once without changing database files",
        path=str(db_path),
        error="resource busy",
    )
    cache.close_sync()


async def test_lmdb_cache_unavailable_and_operation_errors_are_explicit() -> None:
    cache = LmdbCache(":memory:")
    cache.is_mem = False
    cache.env = None
    cache.db = None

    with pytest.raises(LmdbStorageUnavailableError):
        len(cache)
    with pytest.raises(LmdbStorageUnavailableError):
        assert "k" in cache
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.set("k", b"value")
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.get("k", b"default")

    mock_env = MagicMock()
    mock_env.begin.side_effect = lmdb.Error("forced")
    cache.env = mock_env
    cache.db = MagicMock()

    with pytest.raises(LmdbStorageError):
        len(cache)
    with pytest.raises(LmdbStorageError):
        assert "k" in cache
    with pytest.raises(LmdbStorageError):
        await cache.set("k", b"value")
    with pytest.raises(LmdbStorageError):
        await cache.get("k", b"default")


def test_invalid_lmdb_and_lock_files_are_preserved(tmp_path: Path, mocker: MockerFixture) -> None:
    """Invalid/incompatible files must not be deleted or replaced during open."""
    db_file = tmp_path / "invalid_with_lock.db"
    lock_file = Path(f"{db_file}-lock")
    original_db = b"NOT A VALID LMDB FILE"
    original_lock = b"STALE LOCK"
    db_file.write_bytes(original_db)
    lock_file.write_bytes(original_lock)

    mocker.patch("lmdb.open", side_effect=lmdb.InvalidError("not a valid LMDB environment"))
    with pytest.raises(LmdbInvalidDatabaseError):
        LmdbDeque(str(db_file), maxlen=8)

    assert db_file.read_bytes() == original_db
    assert lock_file.read_bytes() == original_lock
    assert list(tmp_path.glob("*.corrupt.*")) == []


async def test_vacuum_reopens_environment_when_replace_fails_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If replacing the compacted file fails after env.close(), the caller must reopen cleanly."""
    db_file = tmp_path / "vacuum_fail.db"
    compact_file = Path(f"{db_file}.compact")
    dq = LmdbDeque(str(db_file), maxlen=8)
    try:
        await dq.append(b"entry-1")
        assert len(dq) == 1

        def fail_replace(self: Path, target: Path) -> Path:
            raise OSError(f"Simulated rename failure: {self} -> {target}")

        monkeypatch.setattr(Path, "replace", fail_replace)
        await dq.vacuum()

        assert not compact_file.exists()
        assert dq.env is not None
        assert len(dq) == 1
        assert await dq.peek() == b"entry-1"
        await dq.append(b"entry-2")
        assert await dq.popleft() == b"entry-1"
        assert await dq.popleft() == b"entry-2"
    finally:
        await dq.close()


def test_vacuum_reopen_failure_is_propagated(tmp_path: Path, mocker: MockerFixture) -> None:
    """A closed environment that cannot be reopened is an explicit storage failure."""
    db_file = tmp_path / "reopen_fail.db"
    mock_env = MagicMock()

    def write_compact(dest: str, *, compact: bool = False) -> None:
        _ = compact
        Path(dest).write_bytes(b"compacted")

    mock_env.copy.side_effect = write_compact

    def fail_reopen() -> None:
        raise lmdb.Error("reopen failed")

    mock_logger = mocker.patch("mcubridge.state.storage.logger")
    with pytest.raises(LmdbStorageError, match="reopen after vacuum failed"):
        vacuum_lmdb_env(str(db_file), "deque.db", mock_env, fail_reopen)

    mock_env.close.assert_called_once()
    mock_logger.error.assert_called_once()


# --- Consolidated from test_mailbox.py ---


@settings(max_examples=20)
@given(
    maxlen=st.integers(min_value=1, max_value=16),
    items=st.lists(st.binary(min_size=1, max_size=32), min_size=1, max_size=32),
)
def test_mailbox_static_queue_overflow(maxlen: int, items: list[bytes]) -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = LmdbDeque(path=str(Path(tmp) / "mailbox.db"), maxlen=maxlen)
            for item in items:
                await q.append(item)
            expected = items[-maxlen:]
            assert len(q) == len(expected)
            for exp in expected:
                assert await q.popleft() == exp
            assert len(q) == 0

    asyncio.run(_run())


# --- Consolidated from test_state_storage_status_surgical.py ---

_write_status_file = status_mod.write_status_file


_vacuum_lmdb_env = storage_mod.vacuum_lmdb_env


@pytest.fixture
def state_setup(tmp_path: Path) -> Iterator[tuple[RuntimeState, RuntimeConfig]]:

    fs_root = f".tmp_tests/st-fs-{os.getpid()}-{time.time_ns()}"
    spool = f".tmp_tests/st-spool-{os.getpid()}-{time.time_ns()}"
    Path(fs_root).mkdir(exist_ok=True, parents=True)
    Path(spool).mkdir(exist_ok=True, parents=True)
    config = RuntimeConfig(
        file_system_root=fs_root,
        cloud_spool_dir=spool,
        allow_non_tmp_paths=True,
    )
    state = create_runtime_state(config)
    try:
        yield state, config
    finally:
        state.cleanup()


async def test_status_writer_periodic_ticks(
    state_setup: tuple[RuntimeState, RuntimeConfig],
) -> None:
    state, _config = state_setup
    task = asyncio.create_task(status_writer(state, interval=1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_status_writer_handles_exception(
    state_setup: tuple[RuntimeState, RuntimeConfig],
) -> None:
    state, _config = state_setup
    invalid_file = Path("/proc/invalid_status_dir_test/status.json")
    task = asyncio.create_task(status_writer(state, interval=1, status_file=invalid_file))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_write_status_file_handles_oserror() -> None:
    from mcubridge.protocol import cloud_gateway_pb2 as pb

    status_msg = pb.BridgeStatus()
    invalid_file = Path("/proc/invalid_status_dir_test/status.json")
    assert write_status_file(status_msg, status_file=invalid_file) is False


async def test_invalid_deque_database_is_preserved(tmp_path: Path) -> None:
    db_path = tmp_path / "invalid_deque.db"
    original = b"NOT A VALID LMDB FILE"
    db_path.write_bytes(original)

    with pytest.raises(LmdbInvalidDatabaseError):
        LmdbDeque(str(db_path), maxlen=10)

    assert db_path.read_bytes() == original


async def test_lmdb_deque_concurrent_worker_mutations_preserve_length(tmp_path: Path) -> None:
    deque = LmdbDeque(str(tmp_path / "concurrent_deque.db"))
    expected = [f"entry-{index}".encode("ascii") for index in range(24)]

    append_results = await asyncio.gather(*(deque.append(item) for item in expected))
    assert append_results == [0] * len(expected)
    assert len(deque) == len(expected)

    popped = await asyncio.gather(*(deque.popleft() for _ in expected))
    assert sorted(popped) == sorted(expected)
    assert len(deque) == 0
    await deque.close()


async def test_lmdb_deque_popleft_empty_raises(tmp_path: object) -> None:
    db_path = str(tmp_path) + "/empty_deque.db"
    deque = LmdbDeque(db_path)
    with pytest.raises(IndexError):
        await deque.popleft()
    await deque.close()


async def test_invalid_cache_database_is_preserved(tmp_path: Path) -> None:
    db_path = tmp_path / "invalid_cache.db"
    original = b"GARBAGE"
    db_path.write_bytes(original)

    with pytest.raises(LmdbInvalidDatabaseError):
        LmdbCache(str(db_path))

    assert db_path.read_bytes() == original


@given(
    maxlen=st.integers(min_value=1, max_value=8),
    items=st.lists(st.binary(min_size=1, max_size=32), min_size=1, max_size=20),
)
async def test_lmdb_deque_multi_overflow_trimming(
    tmp_path_factory: pytest.TempPathFactory, maxlen: int, items: list[bytes]
) -> None:
    """Property: LmdbDeque always retains exactly min(N, maxlen) tail elements in FIFO order."""
    db_path = str(tmp_path_factory.mktemp("deque_overflow")) + "/overflow.db"
    deque = LmdbDeque(db_path, maxlen=maxlen)

    for item in items:
        await deque.append(item)

    expected_len = min(len(items), maxlen)
    assert len(deque) == expected_len

    expected_tail = items[-expected_len:]
    popped = [await deque.popleft() for _ in range(expected_len)]
    assert popped == expected_tail
    assert len(deque) == 0
    await deque.close()


async def test_lmdb_cache_and_vacuum_edge_branches(tmp_path: Path) -> None:
    """Unavailable storage is explicit; recoverable compaction failures stay non-destructive."""
    with pytest.raises(LmdbStorageUnavailableError):
        await anyio.to_thread.run_sync(_vacuum_lmdb_env, str(tmp_path), "test.db", None, lambda: None)

    db_path = str(tmp_path) + "/edge_branches.db"
    kv = LmdbCache(db_path)
    await kv.set("alpha", b"111")
    assert await kv.get("alpha") == b"111"
    await kv.close()

    faulty_env = MagicMock()
    faulty_env.copy.side_effect = lmdb.Error("Copy fail")
    target_dir = tmp_path / "faulty"
    target_dir.mkdir(parents=True, exist_ok=True)
    compact_dir = Path(str(target_dir / "faulty.db") + ".compact")
    compact_dir.mkdir(parents=True, exist_ok=True)
    try:
        await anyio.to_thread.run_sync(_vacuum_lmdb_env, str(target_dir), "faulty.db", faulty_env, lambda: None)
    finally:
        compact_dir.rmdir()


async def test_lmdb_cache_len_contains(tmp_path: Path) -> None:
    """Verify normal persistent/memory behavior and explicit unavailable errors."""
    db_path = str(tmp_path / "cache_ext.db")
    kv = LmdbCache(db_path)
    assert len(kv) == 0
    assert "key1" not in kv

    await kv.set("key1", b"val1")
    await kv.set("key2", b"val2")
    assert len(kv) == 2
    assert "key1" in kv
    assert "key3" not in kv

    saved_env, saved_db = kv.env, kv.db
    kv.env = None
    kv.db = None
    with pytest.raises(LmdbStorageUnavailableError):
        len(kv)
    with pytest.raises(LmdbStorageUnavailableError):
        assert "key1" in kv
    kv.env, kv.db = saved_env, saved_db

    mem_kv = LmdbCache(":memory:")
    assert len(mem_kv) == 0
    assert "mkey" not in mem_kv
    await mem_kv.set("mkey", b"mval")
    assert await mem_kv.get("mkey") == b"mval"
    assert len(mem_kv) == 1
    assert "mkey" in mem_kv
    await mem_kv.close()
    await kv.close()


async def test_open_lmdb_env_dir_branch(tmp_path: Path) -> None:
    cache = LmdbCache(str(tmp_path))
    try:
        await cache.set("k", b"v")
        assert await cache.get("k") == b"v"
    finally:
        await cache.close()


def test_open_lmdb_env_raises_after_retry_exhaustion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def fail_open(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise lmdb.Error("persistent database failure")

    monkeypatch.setattr(storage_mod.lmdb, "open", fail_open)
    with pytest.raises(LmdbStorageError):
        LmdbCache(str(tmp_path / "unavailable.db"))
    assert attempts == 2


async def test_lmdb_deque_popleft_none_val(tmp_path: Path) -> None:
    db_path = str(tmp_path / "deque.db")
    q = LmdbDeque(db_path)
    try:
        mock_env = MagicMock()
        mock_txn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.first.return_value = True
        mock_cursor.key.return_value = b"\x00" * 8
        mock_cursor.pop.return_value = None
        mock_txn.cursor.return_value = mock_cursor
        mock_env.begin.return_value.__enter__.return_value = mock_txn
        q.env = mock_env
        with pytest.raises(IndexError, match="popleft from empty deque"):
            await q.popleft()
    finally:
        await q.close()


async def test_lmdb_deque_no_env_safety() -> None:
    deque = LmdbDeque(":memory:")
    deque.is_mem = False
    deque.env = None
    deque.db = None

    with pytest.raises(LmdbStorageUnavailableError):
        await deque.append(b"test")
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.popleft()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.peek()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.vacuum()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.clear()
    with pytest.raises(LmdbStorageUnavailableError):
        len(deque)
    await deque.close()


async def test_lmdb_closed_resource_operations_fail_explicitly(tmp_path: Path) -> None:
    deque = LmdbDeque(str(tmp_path / "closed_deque.db"))
    await deque.append(b"entry")
    await deque.close()
    await deque.close()
    with pytest.raises(LmdbStorageUnavailableError):
        len(deque)
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.clear()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.vacuum()

    cache = LmdbCache(str(tmp_path / "closed_cache.db"))
    await cache.set("before-close", b"value")
    await cache.close()
    await cache.close()
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.set("after-close", b"ignored")
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.get("after-close", b"default")
    with pytest.raises(LmdbStorageUnavailableError):
        len(cache)
    with pytest.raises(LmdbStorageUnavailableError):
        assert "before-close" in cache


async def test_lmdb_deque_missing_database_handles_all_operations() -> None:
    deque = LmdbDeque(":memory:")
    deque.is_mem = False
    deque.env = None
    deque.db = None

    with pytest.raises(LmdbStorageUnavailableError):
        await deque.append(b"discarded")
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.clear()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.vacuum()
    with pytest.raises(LmdbStorageUnavailableError):
        len(deque)
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.popleft()
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.peek()
    await deque.close()


async def test_lmdb_cache_unavailable_environment_fails_explicitly() -> None:
    cache = LmdbCache(":memory:")
    cache.is_mem = False
    cache.env = None
    cache.db = None

    with pytest.raises(LmdbStorageUnavailableError):
        await cache.set("key", b"value")
    with pytest.raises(LmdbStorageUnavailableError):
        await cache.get("key", b"fallback")
    with pytest.raises(LmdbStorageUnavailableError):
        len(cache)
    with pytest.raises(LmdbStorageUnavailableError):
        assert "key" in cache
    await cache.close()


async def test_lmdb_worker_callbacks_raise_when_environment_closes_during_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deque = LmdbDeque(str(tmp_path / "deque_race.db"))
    cache = LmdbCache(str(tmp_path / "cache_race.db"))

    async def run_with_missing_environment(
        target: LmdbDeque | LmdbCache,
        func: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> object:
        original_env = target.env
        target.env = None
        try:
            return func(*args, **kwargs)
        finally:
            target.env = original_env

    original_run_sync = anyio.to_thread.run_sync
    try:

        async def deque_worker(func: Callable[..., object], *args: object, **kwargs: object) -> object:
            return await run_with_missing_environment(deque, func, *args, **kwargs)

        monkeypatch.setattr(anyio.to_thread, "run_sync", deque_worker)
        with pytest.raises(LmdbStorageUnavailableError):
            await deque.append(b"raced")
        with pytest.raises(LmdbStorageUnavailableError):
            await deque.clear()
        with pytest.raises(LmdbStorageUnavailableError):
            await deque.vacuum()
        monkeypatch.setattr(anyio.to_thread, "run_sync", original_run_sync)

        async def cache_worker(func: Callable[..., object], *args: object, **kwargs: object) -> object:
            return await run_with_missing_environment(cache, func, *args, **kwargs)

        monkeypatch.setattr(anyio.to_thread, "run_sync", cache_worker)
        with pytest.raises(LmdbStorageUnavailableError):
            await cache.set("raced", b"value")
        with pytest.raises(LmdbStorageUnavailableError):
            await cache.get("raced", b"fallback")
    finally:
        monkeypatch.setattr(anyio.to_thread, "run_sync", original_run_sync)
        await deque.close()
        await cache.close()


async def test_lmdb_deque_big_endian_ordering_beyond_256_entries(tmp_path: Path) -> None:
    """Keys use portable big-endian >Q encoding so FIFO ordering holds across >256 entries."""
    deque = LmdbDeque(str(tmp_path / "be_order.db"), maxlen=512)
    try:
        expected = [f"item-{i:04d}".encode("ascii") for i in range(300)]
        for item in expected:
            await deque.append(item)
        assert len(deque) == 300
        popped = [await deque.popleft() for _ in range(300)]
        assert popped == expected
    finally:
        await deque.close()


async def test_lmdb_deque_vacuum_reopen_failure_clears_closed_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If vacuum fails to reopen after close, stale handles are cleared so callers get unavailable."""
    deque = LmdbDeque(str(tmp_path / "vacuum_reopen_clear.db"), maxlen=8)
    await deque.append(b"entry")

    def fail_open(*_args: object, **_kwargs: object) -> None:
        raise lmdb.Error("forced reopen failure")

    monkeypatch.setattr(storage_mod.lmdb, "open", fail_open)
    with pytest.raises(LmdbStorageError, match="reopen after vacuum failed"):
        await deque.vacuum()

    assert deque.env is None
    assert deque.db is None
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.peek()


def test_write_status_file_cleans_up_temp_file_on_chmod_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcubridge.protocol import cloud_gateway_pb2 as pb

    target = tmp_path / "status.json"

    def fail_chmod(self: Path, _mode: int) -> None:
        raise OSError(f"chmod denied for {self}")

    monkeypatch.setattr(Path, "chmod", fail_chmod)
    assert write_status_file(pb.BridgeStatus(), status_file=target) is False
    assert list(tmp_path.iterdir()) == []
