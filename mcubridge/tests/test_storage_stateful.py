"""SIL-2 stateful property testing for persistent and in-memory LMDB queues."""

from __future__ import annotations

import asyncio
import collections
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

import hypothesis.stateful as h_stateful
import pytest
from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule
from mcubridge.state.storage import LmdbDeque

run_state_machine_as_test: Callable[[type[RuleBasedStateMachine]], None] = cast(
    Any, h_stateful
).run_state_machine_as_test

_MAXLEN = 15


class LmdbDequeStateMachine(RuleBasedStateMachine):
    """Shared behavioral model for both LmdbDeque storage backends."""

    persistent = False
    items = Bundle("items")

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.temp_dir: TemporaryDirectory[str] | None = None
        if self.persistent:
            self.temp_dir = TemporaryDirectory()
            location = str(Path(self.temp_dir.name) / "stateful_deque")
        else:
            location = ":memory:"
        self.deque = LmdbDeque(location, maxlen=_MAXLEN)
        self.model: collections.deque[bytes] = collections.deque(maxlen=_MAXLEN)

    def teardown(self) -> None:
        try:
            self.loop.run_until_complete(self.deque.close())
        finally:
            self.loop.close()
            if self.temp_dir is not None:
                self.temp_dir.cleanup()
        super().teardown()

    @rule(target=items, data=st.binary(min_size=1, max_size=256))
    def push(self, data: bytes) -> bytes:
        self.loop.run_until_complete(self.deque.append(data))
        self.model.append(data)
        assert len(self.deque) == len(self.model)
        return data

    @rule()
    def pop(self) -> None:
        if not self.model:
            with pytest.raises(IndexError):
                self.loop.run_until_complete(self.deque.popleft())
            return
        assert self.loop.run_until_complete(self.deque.popleft()) == self.model.popleft()

    @rule()
    def peek(self) -> None:
        if not self.model:
            with pytest.raises(IndexError):
                self.loop.run_until_complete(self.deque.peek())
            return
        assert self.loop.run_until_complete(self.deque.peek()) == self.model[0]

    @rule()
    def clear(self) -> None:
        self.loop.run_until_complete(self.deque.clear())
        self.model.clear()
        assert len(self.deque) == 0

    @rule()
    def vacuum(self) -> None:
        if self.persistent:
            self.loop.run_until_complete(self.deque.vacuum())
        assert len(self.deque) == len(self.model)

    @invariant()
    def verify_queue_invariants(self) -> None:
        assert len(self.deque) == len(self.model)
        assert len(self.deque) <= _MAXLEN


class LmdbDequeDiskStateMachine(LmdbDequeStateMachine):
    """Stateful model verification for persistent on-disk LmdbDeque."""

    persistent = True


class LmdbDequeMemoryStateMachine(LmdbDequeStateMachine):
    """Stateful model verification for in-memory LmdbDeque."""


def test_lmdb_deque_disk_state_machine() -> None:
    """Run stateful property tests for disk-backed LmdbDeque."""
    run_state_machine_as_test(LmdbDequeDiskStateMachine)


def test_lmdb_deque_memory_state_machine() -> None:
    """Run stateful property tests for in-memory LmdbDeque."""
    run_state_machine_as_test(LmdbDequeMemoryStateMachine)


def test_lmdb_deque_fails_closed_when_environment_cannot_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcubridge.state.storage import LmdbStorageUnavailableError

    def unavailable_environment(*_args: Any, **_kwargs: Any) -> None:
        raise LmdbStorageUnavailableError("storage unavailable")

    monkeypatch.setattr("mcubridge.state.storage._open_lmdb_env", unavailable_environment)
    with pytest.raises(LmdbStorageUnavailableError):
        LmdbDeque(str(tmp_path / "unavailable.db"))
