"""Regression tests for previously unvisited failure and initialization branches."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from hypothesis import given, strategies as st
import pytest

import mcubridge.state.storage as storage_mod
from mcubridge.config.settings import RuntimeConfig
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.state.storage import LmdbCache, LmdbStorageError


def test_lmdb_cache_rejects_persistent_open_failure_without_false_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed persistent open must abort construction rather than expose a RAM-like cache."""
    open_mock = Mock(side_effect=OSError("storage unavailable"))
    monkeypatch.setattr(storage_mod.lmdb, "open", open_mock)

    with pytest.raises(LmdbStorageError, match="database and lock files were left untouched"):
        LmdbCache(str(tmp_path / "unavailable.db"))

    assert open_mock.call_count == 2


@given(
    unknown=st.integers(min_value=0, max_value=1000),
    decode=st.integers(min_value=0, max_value=1000),
    attempts=st.integers(min_value=0, max_value=1000),
    successes=st.integers(min_value=0, max_value=1000),
    beats=st.integers(min_value=0, max_value=1000),
)
def test_runtime_state_restores_explicit_metric_counters(
    unknown: int, decode: int, attempts: int, successes: int, beats: int
) -> None:
    """Explicit persisted counters must be copied into the live metrics object."""
    state = RuntimeState(
        unknown_command_count=unknown,
        serial_decode_errors=decode,
        handshake_attempts=attempts,
        handshake_successes=successes,
        watchdog_beats=beats,
    )

    assert state.unknown_command_count == unknown
    assert state.serial_decode_errors == decode
    assert state.handshake_attempts == attempts
    assert state.handshake_successes == successes
    assert state.watchdog_beats == beats


def test_runtime_state_initializes_degraded_cloud_link() -> None:
    """A persisted degraded-spool flag must restore the cloud FSM state."""
    state = RuntimeState(
        cloud_link_state="connected_tls",
        cloud_spool_degraded=True,
    )

    assert state.cloud_fsm.spooling_degraded.is_active


async def test_runtime_state_reconfigure_closes_and_reopens_lmdb_handles(tmp_path: Path) -> None:
    """Reconfiguration must close old LMDB handles before opening the same paths again."""
    config = RuntimeConfig()
    config.file_system_root = str(tmp_path)
    config.allow_non_tmp_paths = True
    state = create_runtime_state(config)

    try:
        assert state.mailbox_queue.env is not None
        assert state.datastore_cache is not None
        assert state.datastore_cache.env is not None

        await state.mailbox_queue.append(b"persisted-before-reconfigure")
        state.configure()

        assert state.mailbox_queue.env is not None
        assert state.datastore_cache is not None
        assert state.datastore_cache.env is not None
        assert len(state.mailbox_queue) == 1
        await state.mailbox_queue.append(b"after-reconfigure")
        assert len(state.mailbox_queue) == 2

        old_queue = state.mailbox_queue
        old_cache = state.datastore_cache
        state.cleanup()

        assert old_queue.env is None
        assert old_cache is not None
        assert old_cache.env is None
    finally:
        state.cleanup()
