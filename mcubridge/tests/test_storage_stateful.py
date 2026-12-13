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
from mcubridge.state.storage import LmdbCache, LmdbDeque

run_state_machine_as_test: Callable[[type[RuleBasedStateMachine]], None] = cast(
    Any, h_stateful
).run_state_machine_as_test

_MAXLEN = 15


class LmdbDequeStateMachine(RuleBasedStateMachine):
    """Shared behavioral model for both LmdbDeque storage backends."""

    persistent = False
    items: Bundle[bytes] = Bundle("items")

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


def test_lmdb_deque_keeps_zero_length_when_environment_cannot_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable_environment(*_args: Any, **_kwargs: Any) -> tuple[None, None]:
        return None, None

    monkeypatch.setattr("mcubridge.state.storage._open_lmdb_env", unavailable_environment)
    deque = LmdbDeque(str(tmp_path / "unavailable.db"))

    assert len(deque) == 0


class LmdbCacheStateMachine(RuleBasedStateMachine):
    """Shared behavioral model for both LmdbCache storage backends."""

    persistent = False
    keys: Bundle[str] = Bundle("keys")

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.temp_dir: TemporaryDirectory[str] | None = None
        if self.persistent:
            self.temp_dir = TemporaryDirectory()
            self.location = str(Path(self.temp_dir.name) / "stateful_cache")
        else:
            self.location = ":memory:"
        self.cache = LmdbCache(self.location)
        self.model: dict[str, bytes] = {}

    def teardown(self) -> None:
        try:
            self.loop.run_until_complete(self.cache.close())
        finally:
            self.loop.close()
            if self.temp_dir is not None:
                self.temp_dir.cleanup()
        super().teardown()

    @rule(
        target=keys,
        key=st.text(
            alphabet=st.characters(min_codepoint=33, max_codepoint=126),
            min_size=1,
            max_size=32,
        ),
        value=st.binary(min_size=0, max_size=256),
    )
    def set_new_key(self, key: str, value: bytes) -> str:
        self.loop.run_until_complete(self.cache.set(key, value))
        self.model[key] = value
        assert key in self.cache
        return key

    @rule(key=keys, value=st.binary(min_size=0, max_size=256))
    def overwrite_key(self, key: str, value: bytes) -> None:
        self.loop.run_until_complete(self.cache.set(key, value))
        self.model[key] = value
        assert self.loop.run_until_complete(self.cache.get(key)) == value

    @rule(key=keys)
    def get_existing(self, key: str) -> None:
        assert self.loop.run_until_complete(self.cache.get(key)) == self.model[key]

    @rule(
        key=st.text(
            alphabet=st.characters(min_codepoint=33, max_codepoint=126),
            min_size=1,
            max_size=32,
        ),
        default=st.binary(min_size=1, max_size=16),
    )
    def get_missing_or_known(self, key: str, default: bytes) -> None:
        expected = self.model.get(key, default)
        assert self.loop.run_until_complete(self.cache.get(key, default)) == expected

    @rule()
    def reopen_persistent_cache(self) -> None:
        if not self.persistent:
            return
        self.loop.run_until_complete(self.cache.close())
        self.cache = LmdbCache(self.location)
        for key, value in self.model.items():
            assert self.loop.run_until_complete(self.cache.get(key)) == value

    @invariant()
    def verify_cache_invariants(self) -> None:
        assert len(self.cache) == len(self.model)
        for key in self.model:
            assert key in self.cache


class LmdbCacheDiskStateMachine(LmdbCacheStateMachine):
    """Stateful model verification for persistent on-disk LmdbCache."""

    persistent = True


class LmdbCacheMemoryStateMachine(LmdbCacheStateMachine):
    """Stateful model verification for in-memory LmdbCache."""


def test_lmdb_cache_disk_state_machine() -> None:
    """Run stateful property tests for disk-backed LmdbCache."""
    run_state_machine_as_test(LmdbCacheDiskStateMachine)


def test_lmdb_cache_memory_state_machine() -> None:
    """Run stateful property tests for in-memory LmdbCache."""
    run_state_machine_as_test(LmdbCacheMemoryStateMachine)
