"""Persistent FIFO and key/value storage backed by LMDB.

Persistent operations fail explicitly when LMDB is unavailable. Confirmed
corruption is quarantined and startup fails closed to prevent silent data loss.
Ambiguous I/O, locking, and capacity failures are retried without changing files;
invalid or incompatible database files remain untouched.
"""

from __future__ import annotations

import collections
import struct
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar
from uuid import uuid4

import anyio.to_thread
import lmdb
import structlog

logger = structlog.get_logger(__name__)

T = TypeVar("T")
_U64 = struct.Struct("=Q")


class LmdbStorageError(RuntimeError):
    """A persistent LMDB operation failed; no successful persistence is implied."""


class LmdbCorruptionError(LmdbStorageError):
    """LMDB explicitly detected damaged pages or a failed database integrity check."""


class LmdbInvalidDatabaseError(LmdbStorageError):
    """The file is not a compatible LMDB environment; the original file is preserved."""


class LmdbStorageUnavailableError(LmdbStorageError):
    """A persistent storage handle is closed or unavailable."""


def _exception_types(*names: str) -> tuple[type[BaseException], ...]:
    """Return exception classes present in the installed py-lmdb build."""
    return tuple(
        error_type
        for name in names
        if isinstance(error_type := getattr(lmdb, name, None), type)
        and issubclass(error_type, BaseException)
    )


_CORRUPTION_ERRORS = _exception_types(
    "CorruptedError",
    "PageNotFoundError",
    "PanicError",
    "BadChecksumError",
)
_INVALID_DATABASE_ERRORS = _exception_types("InvalidError", "VersionMismatchError")


def _storage_failure(path: str, operation: str, exc: BaseException) -> LmdbStorageError:
    message = f"LMDB {operation} failed for {path}; database and lock files were left untouched: {exc}"
    if _CORRUPTION_ERRORS and isinstance(exc, _CORRUPTION_ERRORS):
        return LmdbCorruptionError(message)
    if _INVALID_DATABASE_ERRORS and isinstance(exc, _INVALID_DATABASE_ERRORS):
        return LmdbInvalidDatabaseError(message)
    return LmdbStorageError(message)


def _require_environment(
    env: lmdb.Environment | None,
    db: Any,
    path: str,
) -> tuple[lmdb.Environment, Any]:
    if env is None or db is None:
        raise LmdbStorageUnavailableError(
            f"Persistent LMDB storage is unavailable for {path}; refusing to report an empty store or drop data"
        )
    return env, db


def _quarantine_corrupt_environment(env_path: str) -> tuple[Path | None, Path | None]:
    """Move a confirmed-corrupt data file and lock file aside without deleting either."""
    data_path = Path(env_path)
    lock_path = Path(f"{env_path}-lock")
    suffix = uuid4().hex
    quarantined_data = Path(f"{env_path}.corrupt.{suffix}")
    quarantined_lock = Path(f"{env_path}-lock.corrupt.{suffix}")
    moved: list[tuple[Path, Path]] = []

    try:
        if data_path.exists():
            data_path.replace(quarantined_data)
            moved.append((data_path, quarantined_data))
        if lock_path.exists():
            lock_path.replace(quarantined_lock)
            moved.append((lock_path, quarantined_lock))
    except OSError as exc:
        rollback_errors: list[str] = []
        for original_path, quarantine_path in reversed(moved):
            try:
                quarantine_path.replace(original_path)
            except OSError as rollback_exc:
                rollback_errors.append(f"{quarantine_path} -> {original_path}: {rollback_exc}")
        if rollback_errors:
            logger.critical(
                "LMDB corruption quarantine rollback was incomplete",
                path=env_path,
                rollback_errors=rollback_errors,
            )
        raise LmdbStorageError(
            f"LMDB corruption was detected for {env_path}, but its files could not be safely quarantined: {exc}"
        ) from exc

    return (
        quarantined_data if quarantined_data.exists() else None,
        quarantined_lock if quarantined_lock.exists() else None,
    )


def _open_lmdb_env(
    path: str,
    db_name: bytes,
    default_file: str,
    map_size: int = 10485760,
    *,
    integerkey: bool = False,
) -> tuple[lmdb.Environment, Any]:
    """Open LMDB; quarantine typed corruption and fail closed, retry transient errors safely."""
    requested_path = Path(path)
    try:
        if requested_path.is_dir():
            env_path = str(requested_path / default_file)
        else:
            requested_path.parent.mkdir(parents=True, exist_ok=True)
            env_path = path
    except OSError as exc:
        raise _storage_failure(path, "directory preparation", exc) from exc

    def _open_once() -> tuple[lmdb.Environment, Any]:
        env: lmdb.Environment | None = None
        try:
            env = lmdb.open(
                env_path,
                max_dbs=1,
                map_size=map_size,
                readahead=False,
                meminit=False,
                map_async=True,
                subdir=False,
            )
            db = env.open_db(db_name, integerkey=integerkey)
            return env, db
        except (lmdb.Error, OSError):
            if env is not None:
                try:
                    env.close()
                except (lmdb.Error, OSError):
                    logger.exception("Failed to close partially opened LMDB environment", path=env_path)
            raise

    try:
        return _open_once()
    except (lmdb.Error, OSError) as exc:
        failure = _storage_failure(env_path, "open", exc)
        if isinstance(failure, LmdbInvalidDatabaseError):
            logger.error(
                "LMDB file is invalid or incompatible; original data and lock files were preserved",
                path=env_path,
                error=str(exc),
            )
            raise failure from exc

        if isinstance(failure, LmdbCorruptionError):
            quarantined_data, quarantined_lock = _quarantine_corrupt_environment(env_path)
            logger.critical(
                "Confirmed LMDB corruption; original files were quarantined and startup was stopped to prevent silent data loss",
                path=env_path,
                quarantined_data=str(quarantined_data) if quarantined_data else None,
                quarantined_lock=str(quarantined_lock) if quarantined_lock else None,
                error=str(exc),
            )
            raise LmdbCorruptionError(
                f"LMDB corruption was detected at {env_path}; original files were quarantined "
                "and automatic empty-database replacement was refused"
            ) from exc

        logger.warning(
            "LMDB open failed with an ambiguous or transient error; retrying once without changing database files",
            path=env_path,
            error=str(exc),
        )
        try:
            return _open_once()
        except (lmdb.Error, OSError) as retry_exc:
            logger.error(
                "LMDB remains unavailable after a non-destructive retry; database files were preserved",
                path=env_path,
                error=str(retry_exc),
            )
            raise _storage_failure(env_path, "open retry", retry_exc) from retry_exc


def vacuum_lmdb_env(path: str, default_file: str, env: lmdb.Environment | None, reopen_cb: Any) -> None:
    """Compact LMDB without deleting source data or suppressing a failed reopen."""
    if env is None:
        raise LmdbStorageUnavailableError(f"Cannot compact unavailable LMDB environment: {path}")
    requested_path = Path(path)
    env_path = requested_path / default_file if requested_path.is_dir() else requested_path
    compact_path = Path(str(env_path) + ".compact")
    closed = False
    try:
        env.copy(str(compact_path), compact=True)
        env.close()
        closed = True
        compact_path.replace(env_path)
    except (lmdb.Error, OSError) as exc:
        logger.warning(
            "LMDB vacuum failed; original database was not intentionally removed",
            path=str(env_path),
            error=str(exc),
        )
        try:
            compact_path.unlink(missing_ok=True)
        except OSError as unlink_err:
            logger.warning(
                "Failed to clean up compact database file",
                path=str(compact_path),
                error=str(unlink_err),
            )
        failure = _storage_failure(str(env_path), "vacuum", exc)
        if isinstance(failure, (LmdbCorruptionError, LmdbInvalidDatabaseError)):
            raise failure from exc
    finally:
        if closed:
            try:
                reopen_cb()
            except (lmdb.Error, OSError, LmdbStorageError) as reopen_err:
                logger.error("Failed to reopen LMDB environment after vacuum",
                             path=str(env_path), error=str(reopen_err))
                raise _storage_failure(str(env_path), "reopen after vacuum", reopen_err) from reopen_err


class LmdbDeque:
    """FIFO queue backed by LMDB, with an explicit in-memory mode for tests."""

    def __init__(self, path: str, maxlen: int | None = None) -> None:
        self.path = path
        self.maxlen = maxlen
        self.is_mem = path.startswith(":memory:")
        self._mem: collections.deque[bytes] = collections.deque(maxlen=maxlen)
        self.env: lmdb.Environment | None = None
        self.db: Any = None
        self._length = 0
        self._mutation_lock = Lock()

        if not self.is_mem:
            self._open_env()

    def _open_env(self) -> None:
        env, db = _open_lmdb_env(self.path, b"deque", "deque.db", integerkey=True)
        try:
            with env.begin(db=db) as txn:
                length = txn.stat(db)["entries"]
        except (lmdb.Error, OSError) as exc:
            try:
                env.close()
            except (lmdb.Error, OSError):
                logger.exception("Failed to close LMDB after queue initialization failure", path=self.path)

            failure = _storage_failure(self.path, "queue initialization", exc)
            if isinstance(failure, LmdbCorruptionError):
                requested_path = Path(self.path)
                env_path = str(requested_path / "deque.db") if requested_path.is_dir() else self.path
                quarantined_data, quarantined_lock = _quarantine_corrupt_environment(env_path)
                logger.critical(
                    "LMDB corruption detected while checking queue metadata; files were quarantined and initialization stopped",
                    path=env_path,
                    quarantined_data=str(quarantined_data) if quarantined_data else None,
                    quarantined_lock=str(quarantined_lock) if quarantined_lock else None,
                    error=str(exc),
                )
                raise LmdbCorruptionError(
                    f"LMDB queue metadata is corrupted at {env_path}; original files were quarantined"
                ) from exc
            raise failure from exc
        self.env, self.db, self._length = env, db, length

    def __len__(self) -> int:
        if self.is_mem:
            return len(self._mem)
        _require_environment(self.env, self.db, self.path)
        return self._length

    async def append(self, item: bytes) -> int:
        if self.is_mem:
            trimmed = 1 if self.maxlen is not None and len(self._mem) >= self.maxlen else 0
            self._mem.append(item)
            return trimmed
        return await anyio.to_thread.run_sync(self._append_sync, item)

    def _append_sync(self, item: bytes) -> int:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(write=True, db=db) as txn:
                    cur = txn.cursor(db)
                    next_idx = (_U64.unpack(cur.key())[0] + 1) if cur.last() else 0
                    txn.put(_U64.pack(next_idx), item, db=db)
                    trimmed = 0
                    if self.maxlen is not None:
                        total_entries = txn.stat(db)["entries"]
                        if total_entries > self.maxlen and cur.first():
                            trimmed = total_entries - self.maxlen
                            for _ in range(trimmed):
                                cur.delete()
                    new_length = txn.stat(db)["entries"]
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "append", exc) from exc
            self._length = new_length
            return trimmed

    async def popleft(self) -> bytes:
        if self.is_mem:
            if not self._mem:
                raise IndexError("popleft from empty deque")
            return self._mem.popleft()
        return await anyio.to_thread.run_sync(self._popleft_sync)

    def _popleft_sync(self) -> bytes:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(write=True, db=db, buffers=True) as txn:
                    cur = txn.cursor(db)
                    if not cur.first():
                        raise IndexError("popleft from empty deque")
                    val = cur.pop(cur.key())
                    if val is None:
                        raise IndexError("popleft from empty deque")
                    result = bytes(val)
                    new_length = txn.stat(db)["entries"]
            except IndexError:
                raise
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "popleft", exc) from exc
            self._length = new_length
            return result

    async def peek(self) -> bytes:
        if self.is_mem:
            if not self._mem:
                raise IndexError("peek from empty deque")
            return self._mem[0]
        return await anyio.to_thread.run_sync(self._peek_sync)

    def _peek_sync(self) -> bytes:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(db=db, buffers=True) as txn:
                    cur = txn.cursor(db)
                    if not cur.first():
                        raise IndexError("peek from empty deque")
                    return bytes(cur.value())
            except IndexError:
                raise
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "peek", exc) from exc

    async def clear(self) -> None:
        if self.is_mem:
            self._mem.clear()
        else:
            await anyio.to_thread.run_sync(self._clear_sync)

    def _clear_sync(self) -> None:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(write=True, db=db) as txn:
                    txn.drop(db, delete=False)
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "clear", exc) from exc
            self._length = 0

    async def vacuum(self) -> None:
        """Compact persistent storage; unavailable storage is an error, not a no-op."""
        if not self.is_mem:
            await anyio.to_thread.run_sync(self._vacuum_sync)

    def _vacuum_sync(self) -> None:
        with self._mutation_lock:
            env, _db = _require_environment(self.env, self.db, self.path)
            vacuum_lmdb_env(self.path, "deque.db", env, self._open_env)

    async def close(self) -> None:
        if self.env is not None:
            await anyio.to_thread.run_sync(self.close_sync)

    def close_sync(self) -> None:
        """Close the LMDB environment synchronously for non-async lifecycle hooks."""
        with self._mutation_lock:
            if self.env is not None:
                try:
                    self.env.close()
                except (lmdb.Error, OSError) as exc:
                    raise _storage_failure(self.path, "close", exc) from exc
                self.env = None
                self.db = None
                self._length = 0


class LmdbCache:
    """Key/value cache backed by LMDB, with an explicit in-memory mode for tests."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.is_mem = path.startswith(":memory:")
        self._mem: dict[str, bytes] = {}
        self.env: lmdb.Environment | None = None
        self.db: Any = None
        self._mutation_lock = Lock()

        if not self.is_mem:
            self._open_env()

    def _open_env(self) -> None:
        self.env, self.db = _open_lmdb_env(self.path, b"cache", "cache.db")

    async def set(self, key: str, value: bytes) -> None:
        if self.is_mem:
            self._mem[key] = value
            return
        await anyio.to_thread.run_sync(self._set_sync, key, value)

    def _set_sync(self, key: str, value: bytes) -> None:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(write=True, db=db) as txn:
                    txn.put(key.encode("utf-8"), value, db=db)
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "set", exc) from exc

    async def get(self, key: str, default: T | None = None) -> bytes | T | None:
        if self.is_mem:
            return self._mem.get(key, default)
        return await anyio.to_thread.run_sync(self._get_sync, key, default)

    def _get_sync(self, key: str, default: T | None = None) -> bytes | T | None:
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(db=db, buffers=True) as txn:
                    val = txn.get(key.encode("utf-8"), db=db)
                    return bytes(val) if val is not None else default
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "get", exc) from exc

    def __len__(self) -> int:
        if self.is_mem:
            return len(self._mem)
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(db=db) as txn:
                    return txn.stat(db)["entries"]
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "length", exc) from exc

    def __contains__(self, key: str) -> bool:
        if self.is_mem:
            return key in self._mem
        with self._mutation_lock:
            env, db = _require_environment(self.env, self.db, self.path)
            try:
                with env.begin(db=db, buffers=True) as txn:
                    return txn.get(key.encode("utf-8"), db=db) is not None
            except (lmdb.Error, OSError) as exc:
                raise _storage_failure(self.path, "contains", exc) from exc

    async def close(self) -> None:
        if self.env is not None:
            await anyio.to_thread.run_sync(self.close_sync)

    def close_sync(self) -> None:
        """Close the LMDB environment synchronously for non-async lifecycle hooks."""
        with self._mutation_lock:
            if self.env is not None:
                try:
                    self.env.close()
                except (lmdb.Error, OSError) as exc:
                    raise _storage_failure(self.path, "close", exc) from exc
                self.env = None
                self.db = None
