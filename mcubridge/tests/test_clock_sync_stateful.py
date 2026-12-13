"""SIL-2 stateful property testing for ClockSyncService FSM and telemetry."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import hypothesis.stateful as h_stateful
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import mcu_wire_pb2 as pb
from mcubridge.services.clock_sync import ClockSyncService
from mcubridge.state.context import RuntimeState, create_runtime_state

run_state_machine_as_test: Callable[[type[RuleBasedStateMachine]], None] = cast(
    Any, h_stateful
).run_state_machine_as_test


class _FakeClockSerial:
    def __init__(self) -> None:
        self.rpc_succeeds = True
        self.next_mcu_time_us = 1000
        self.rpcs = SimpleNamespace(
            rpc=SimpleNamespace(
                pb=SimpleNamespace(
                    ClockSyncService=SimpleNamespace(ClockSync="ClockSync"),
                ),
            ),
        )

    async def invoke_rpc(
        self,
        _method: Any,
        req: pb.ClockSyncRequest,
        timeout: float = 0.0,
    ) -> pb.ClockSyncResponse | None:
        _ = timeout
        if not self.rpc_succeeds:
            return None
        return pb.ClockSyncResponse(
            host_time_us=req.host_time_us,
            mcu_time_us=self.next_mcu_time_us,
        )


class _FakeClockRuntime:
    def __init__(self) -> None:
        self.serial_device: _FakeClockSerial | None = _FakeClockSerial()
        self._state: RuntimeState = create_runtime_state(
            RuntimeConfig(
                serial_shared_secret=b"test_secret_1234",
                allow_non_tmp_paths=True,
            )
        )
        self._state.connection_fsm.connect()

    @property
    def serial(self) -> _FakeClockSerial | None:
        return self.serial_device

    @property
    def state(self) -> RuntimeState:
        return self._state


class ClockSyncStateMachine(RuleBasedStateMachine):
    """Behavioral model for ClockSyncService state machine and RTT/offset tracking."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.runtime = _FakeClockRuntime()
        self.service = ClockSyncService(self.runtime)
        self.model_state = "idle"
        self.model_sync_count = 0
        self.model_last_host_time_us = 0

    def teardown(self) -> None:
        try:
            self.runtime.state.cleanup()
        finally:
            self.loop.close()
        super().teardown()

    @rule(
        connected=st.booleans(),
        has_serial=st.booleans(),
        clock_sync_supported=st.booleans(),
    )
    def update_link_capabilities(
        self,
        connected: bool,
        has_serial: bool,
        clock_sync_supported: bool,
    ) -> None:
        if connected and not self.runtime.state.is_connected:
            self.runtime.state.connection_fsm.connect()
        elif not connected and self.runtime.state.is_connected:
            self.runtime.state.connection_fsm.disconnect()
        self.runtime.serial_device = _FakeClockSerial() if has_serial else None
        self.runtime.state.mcu_capabilities = pb.Capabilities(clock_sync=clock_sync_supported)

    @rule(
        rpc_succeeds=st.booleans(),
        mcu_time_us=st.integers(min_value=0, max_value=2**31 - 1),
    )
    def sync_now(self, rpc_succeeds: bool, mcu_time_us: int) -> None:
        if self.runtime.serial_device is not None:
            self.runtime.serial_device.rpc_succeeds = rpc_succeeds
            self.runtime.serial_device.next_mcu_time_us = mcu_time_us

        status = self.loop.run_until_complete(self.service.sync_now())
        serial = self.runtime.serial
        state = self.runtime.state
        if serial is None or not state.is_connected:
            self.model_state = "idle"
            assert status["state"] == "idle"
            assert not status["is_synchronized"]
            return

        caps = state.mcu_capabilities
        if caps is not None and not caps.clock_sync:
            self.model_state = "unsupported"
            assert status["state"] == "unsupported"
            assert not status["is_synchronized"]
            return

        if rpc_succeeds:
            self.model_state = "synchronized"
            if state.clock_last_host_time_us != self.model_last_host_time_us or self.model_last_host_time_us == 0:
                self.model_sync_count = state.clock_sync_count
                self.model_last_host_time_us = state.clock_last_host_time_us
            assert status["state"] == "synchronized"
            assert status["is_synchronized"]
        else:
            if self.model_state in {"synchronized", "degraded"}:
                self.model_state = "degraded"
            else:
                self.model_state = "unsupported"
            assert status["state"] == self.model_state
            assert not status["is_synchronized"]

    @rule(
        host_time_us=st.integers(min_value=1, max_value=2**31 - 1),
        mcu_time_us=st.integers(min_value=0, max_value=2**31 - 1),
    )
    def record_sync(self, host_time_us: int, mcu_time_us: int) -> None:
        is_duplicate = self.model_last_host_time_us == host_time_us and self.model_last_host_time_us != 0
        resp = pb.ClockSyncResponse(host_time_us=host_time_us, mcu_time_us=mcu_time_us)
        status = self.service.record_sync(resp)
        if is_duplicate:
            assert status["state"] == self.model_state
            return

        self.model_sync_count += 1
        self.model_last_host_time_us = host_time_us
        self.model_state = "synchronized"
        assert status["state"] == "synchronized"
        assert self.runtime.state.clock_sync_count == self.model_sync_count

    @invariant()
    def verify_clock_sync_invariants(self) -> None:
        status = self.service.get_status()
        assert status["state"] == self.model_state
        assert self.runtime.state.clock_sync_count == self.model_sync_count
        expected_sync = (
            self.runtime.serial is not None and self.runtime.state.is_connected and self.model_state == "synchronized"
        )
        assert status["is_synchronized"] == expected_sync


def test_clock_sync_state_machine() -> None:
    """Run stateful property tests for ClockSyncService FSM and telemetry."""
    run_state_machine_as_test(ClockSyncStateMachine)
