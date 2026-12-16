"""Tests for LMDB database recreation on corruption and error handling."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import lmdb
import asyncio
import tempfile
from unittest.mock import patch
from hypothesis import given, settings, strategies as st
import pytest
from mcubridge.state.storage import LmdbCache, LmdbDeque, vacuum_lmdb_env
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


@settings(max_examples=10)
@given(item=st.binary(min_size=1, max_size=32))
def test_sqlite_deque_recreate_on_corrupt(item: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = f"{tmp}/deque_test"
        db_error = lmdb.Error("Corrupt DB")
        mock_env = MagicMock()
        mock_env.open_db.return_value = MagicMock()
        mock_txn = MagicMock()
        mock_txn.get.return_value = None
        mock_txn.cursor.return_value = MagicMock(
            first=MagicMock(return_value=False), last=MagicMock(return_value=False)
        )
        mock_env.begin.return_value.__enter__.return_value = mock_txn

        with (
            patch("lmdb.open", side_effect=[db_error, mock_env]) as mock_open,
            patch("mcubridge.state.storage.logger") as mock_logger,
        ):
            dq = LmdbDeque(db_path)
            asyncio.run(dq.append(item))
            assert mock_open.call_count == 2
            mock_logger.warning.assert_any_call(
                "LMDB database corrupt or invalid, recreating",
                path=db_path,
                error=str(db_error),
            )


async def test_lmdb_deque_unlink_os_error(tmp_path: object, mocker: MockerFixture) -> None:
    db_path = str(tmp_path) + "/deque_unlink_test"
    db_error = lmdb.Error("Corrupt DB")

    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()

    mocker.patch("lmdb.open", side_effect=[db_error, mock_env])
    mocker.patch("mcubridge.state.storage.Path.exists", return_value=True)
    mocker.patch("mcubridge.state.storage.Path.unlink", side_effect=OSError("Permission denied"))
    mock_logger = mocker.patch("mcubridge.state.storage.logger")

    LmdbDeque(db_path)

    unlink_call = next(
        c for c in mock_logger.warning.call_args_list if c.args and c.args[0] == "Failed to unlink target path"
    )
    assert unlink_call.kwargs["path"] == db_path


async def test_lmdb_cache_recreate_on_corrupt(tmp_path: object, mocker: MockerFixture) -> None:
    db_path = str(tmp_path) + "/cache_test"
    db_error = lmdb.Error("Corrupt DB")

    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()

    mock_open = mocker.patch("lmdb.open", side_effect=[db_error, mock_env])
    mock_logger = mocker.patch("mcubridge.state.storage.logger")

    cache = LmdbCache(db_path)
    await cache.get("test_key")

    assert mock_open.call_count == 2
    mock_logger.warning.assert_any_call(
        "LMDB database corrupt or invalid, recreating",
        path=db_path,
        error=str(db_error),
    )


async def test_lmdb_cache_unlink_os_error(tmp_path: object, mocker: MockerFixture) -> None:
    db_path = str(tmp_path) + "/cache_unlink_test"
    db_error = lmdb.Error("Corrupt DB")

    mock_env = MagicMock()
    mock_env.open_db.return_value = MagicMock()

    mocker.patch("lmdb.open", side_effect=[db_error, mock_env])
    mocker.patch("mcubridge.state.storage.Path.exists", return_value=True)
    mocker.patch("mcubridge.state.storage.Path.unlink", side_effect=OSError("Permission denied"))
    mock_logger = mocker.patch("mcubridge.state.storage.logger")

    LmdbCache(db_path)

    unlink_call = next(
        c for c in mock_logger.warning.call_args_list if c.args and c.args[0] == "Failed to unlink target path"
    )
    assert unlink_call.kwargs["path"] == db_path


async def test_lmdb_cache_uncovered_branches() -> None:
    cache = LmdbCache(path="/tmp/test_cache_branches.db")
    cache.env = None
    assert len(cache) == 0
    assert ("k" in cache) is False
    await cache.set("k", b"val")
    assert await cache.get("k", b"def") == b"def"

    mock_env = MagicMock()
    mock_env.begin.side_effect = lmdb.Error("forced")
    cache.env = mock_env
    assert len(cache) == 0
    assert ("k" in cache) is False
    assert await cache.get("k", b"def") == b"def"


async def test_corrupt_lmdb_cleanup_unlinks_data_and_lock_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corruption recovery must remove both the data file and its companion -lock file."""
    db_file = tmp_path / "corrupt_with_lock.db"
    lock_file = Path(f"{db_file}-lock")
    db_file.write_bytes(b"NOT A VALID LMDB FILE")
    lock_file.write_bytes(b"STALE CORRUPT LOCK")

    unlinked: list[Path] = []
    real_unlink = Path.unlink

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        unlinked.append(self)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", spy_unlink)

    dq = LmdbDeque(str(db_file), maxlen=8)
    try:
        assert db_file in unlinked
        assert lock_file in unlinked
        assert dq.env is not None
        await dq.append(b"recovered")
        assert len(dq) == 1
        assert await dq.popleft() == b"recovered"
    finally:
        await dq.close()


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


def test_vacuum_logs_warning_when_reopen_callback_fails(tmp_path: Path, mocker: MockerFixture) -> None:
    """A failing reopen callback in finally must be logged cleanly without escaping."""
    db_file = tmp_path / "reopen_fail.db"
    mock_env = MagicMock()

    def write_compact(dest: str, *, compact: bool = False) -> None:
        _ = compact
        Path(dest).write_bytes(b"compacted")

    mock_env.copy.side_effect = write_compact

    def fail_reopen() -> None:
        raise lmdb.Error("reopen failed")

    mock_logger = mocker.patch("mcubridge.state.storage.logger")
    vacuum_lmdb_env(str(db_file), "deque.db", mock_env, fail_reopen)

    mock_env.close.assert_called_once()
    mock_logger.warning.assert_any_call("Failed to reopen LMDB environment after vacuum", error="reopen failed")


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


async def test_lmdb_deque_db_recreation_on_corruption(tmp_path: object) -> None:
    db_path = str(tmp_path) + "/corrupt_deque.db"
    # Write garbage to simulate corrupted database
    with Path(db_path).open("wb") as f:
        f.write(b"NOT A VALID LMDB FILE")

    deque = LmdbDeque(db_path, maxlen=10)
    await deque.append(b"item1")
    assert len(deque) == 1
    assert await deque.peek() == b"item1"
    assert await deque.popleft() == b"item1"
    assert len(deque) == 0

    await deque.clear()
    await deque.vacuum()
    await deque.close()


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
    assert len(deque) == 0


async def test_lmdb_deque_popleft_empty_raises(tmp_path: object) -> None:
    db_path = str(tmp_path) + "/empty_deque.db"
    deque = LmdbDeque(db_path)
    with pytest.raises(IndexError):
        await deque.popleft()
    await deque.close()


async def test_lmdb_cache_corruption_recovery(tmp_path: object) -> None:
    db_path = str(tmp_path) + "/corrupt_kv.db"
    with Path(db_path).open("wb") as f:
        f.write(b"GARBAGE")

    kv = LmdbCache(db_path)
    await kv.set("key1", b"value1")
    assert await kv.get("key1") == b"value1"
    assert await kv.get("nonexistent", b"default") == b"default"
    await kv.close()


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
    """Verify fallback and error paths for LmdbCache and _vacuum_lmdb_env."""
    # 1. Vacuum with None env
    await anyio.to_thread.run_sync(_vacuum_lmdb_env, str(tmp_path), "test.db", None, lambda: None)

    db_path = str(tmp_path) + "/edge_branches.db"
    kv = LmdbCache(db_path)
    await kv.set("alpha", b"111")
    assert await kv.get("alpha") == b"111"
    await kv.close()

    # 2. Vacuum unlink OSError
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
    """Verify LmdbCache __len__ and __contains__ on disk and memory."""
    db_path = str(tmp_path / "cache_ext.db")
    kv = LmdbCache(db_path)

    assert len(kv) == 0
    assert "key1" not in kv

    await kv.set("key1", b"val1")
    await kv.set("key2", b"val2")

    assert len(kv) == 2
    assert "key1" in kv
    assert "key3" not in kv

    # Error and fallback branches with env=None
    saved_env = kv.env
    kv.env = None
    assert len(kv) == 0
    assert "key1" not in kv
    kv.env = saved_env

    # Memory mode verification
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


def test_open_lmdb_env_returns_none_after_retry_exhaustion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def fail_open(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise lmdb.Error("persistent database failure")

    monkeypatch.setattr(storage_mod.lmdb, "open", fail_open)
    cache = LmdbCache(str(tmp_path / "unavailable.db"))

    assert len(cache) == 0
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

    await deque.append(b"test")
    with pytest.raises(IndexError):
        await deque.popleft()
    with pytest.raises(IndexError):
        await deque.peek()
    await deque.vacuum()
    await deque.close()


async def test_lmdb_closed_resource_operations_are_safe(tmp_path: Path) -> None:
    """Exercise idempotent lifecycle and closed-resource fallbacks."""
    deque = LmdbDeque(str(tmp_path / "closed_deque.db"))
    await deque.append(b"entry")
    await deque.close()
    await deque.close()
    assert len(deque) == 0

    # A closed deque must tolerate cleanup/vacuum calls without reopening LMDB.
    await deque.clear()
    await deque.vacuum()
    assert len(deque) == 0

    cache = LmdbCache(str(tmp_path / "closed_cache.db"))
    await cache.set("before-close", b"value")
    await cache.close()
    await cache.close()
    await cache.set("after-close", b"ignored")
    assert await cache.get("after-close", b"default") == b"default"
    assert len(cache) == 0
    assert "before-close" not in cache


async def test_lmdb_deque_missing_database_handles_all_operations() -> None:
    """The unavailable-environment state is a safe no-op for mutations."""
    deque = LmdbDeque(":memory:")
    deque.is_mem = False
    deque.env = None
    deque.db = None

    assert await deque.append(b"discarded") == 0
    await deque.clear()
    await deque.vacuum()
    await deque.close()
    assert len(deque) == 0
    with pytest.raises(IndexError, match="popleft from empty deque"):
        await deque.popleft()
    with pytest.raises(IndexError, match="peek from empty deque"):
        await deque.peek()


async def test_lmdb_cache_unavailable_environment_fallback() -> None:
    """Cache read/write and synchronous inspection tolerate a missing environment."""
    cache = LmdbCache(":memory:")
    cache.is_mem = False
    cache.env = None
    cache.db = None

    await cache.set("key", b"value")
    assert await cache.get("key", b"fallback") == b"fallback"
    assert len(cache) == 0
    assert "key" not in cache
    await cache.close()


async def test_lmdb_worker_callbacks_handle_environment_closing_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise defensive worker-side None checks through public async operations."""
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
        assert await deque.append(b"raced") == 0
        await deque.clear()
        await deque.vacuum()
        await deque.close()
        monkeypatch.setattr(anyio.to_thread, "run_sync", original_run_sync)
        await deque.close()

        async def cache_worker(func: Callable[..., object], *args: object, **kwargs: object) -> object:
            return await run_with_missing_environment(cache, func, *args, **kwargs)

        monkeypatch.setattr(anyio.to_thread, "run_sync", cache_worker)
        await cache.set("raced", b"value")
        assert await cache.get("raced", b"fallback") == b"fallback"
        await cache.close()
        monkeypatch.setattr(anyio.to_thread, "run_sync", original_run_sync)
        await cache.close()
    finally:
        monkeypatch.setattr(anyio.to_thread, "run_sync", original_run_sync)
        await deque.close()
        await cache.close()
