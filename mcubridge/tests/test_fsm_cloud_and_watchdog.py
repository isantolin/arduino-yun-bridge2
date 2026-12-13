"""[SIL-2] Deterministic state machine tests for Cloud, Watchdog, and FileTransfer."""

from __future__ import annotations

from hypothesis.stateful import RuleBasedStateMachine, precondition, rule
from mcubridge.config.settings import RuntimeConfig
from mcubridge.state.context import create_runtime_state
from mcubridge.watchdog import WatchdogKeepalive, WatchdogSupervisorMachine, WatchdogSupervisorState


def test_watchdog_supervisor_machine_lifecycle() -> None:
    """Validate all discrete states and transitions of WatchdogSupervisorMachine."""
    fsm = WatchdogSupervisorMachine()
    assert fsm.initializing.is_active

    fsm.start_healthy()
    assert fsm.healthy.is_active

    fsm.degrade()
    assert fsm.degraded.is_active

    fsm.recover()
    assert fsm.healthy.is_active

    fsm.trip_inhibit()
    assert fsm.critical_inhibit.is_active

    fsm.stop()
    assert fsm.shutdown.is_active


def test_watchdog_keepalive_fsm_integration(runtime_config: RuntimeConfig) -> None:
    """Validate WatchdogKeepalive FSM telemetry tracking."""
    state = create_runtime_state(runtime_config)
    written_bytes: list[bytes] = []

    def mock_write(b: bytes) -> None:
        written_bytes.append(b)

    watchdog = WatchdogKeepalive(
        interval=runtime_config.watchdog_interval,
        state=state,
        write=mock_write,
    )

    assert watchdog.is_healthy()
    assert watchdog.status == WatchdogSupervisorState.INITIALIZING.value
    assert watchdog.fsm.initializing.is_active

    # First kick transitions initializing -> healthy and emits pulse
    watchdog.kick()
    assert watchdog.status == WatchdogSupervisorState.HEALTHY.value
    assert watchdog.fsm.healthy.is_active
    assert len(written_bytes) == 1
    assert state.watchdog_beats == 1

    # Degrade
    watchdog.degrade("High latency on serial")
    assert watchdog.status == WatchdogSupervisorState.DEGRADED.value
    assert watchdog.fsm.degraded.is_active
    assert watchdog.is_healthy()  # Degraded still allows keepalive pulse

    # Kick while degraded recovers to healthy
    watchdog.kick()
    assert watchdog.status == WatchdogSupervisorState.HEALTHY.value
    assert watchdog.fsm.healthy.is_active
    assert len(written_bytes) == 2

    # Trip inhibit
    watchdog.trip_inhibit("Hardware fault detected")
    assert watchdog.status == WatchdogSupervisorState.CRITICAL_INHIBIT.value
    assert watchdog.fsm.critical_inhibit.is_active
    assert not watchdog.is_healthy()

    # Kick while inhibited does NOT write pulse
    watchdog.kick()
    assert len(written_bytes) == 2  # No new pulse


class WatchdogSupervisorStateMachine(RuleBasedStateMachine):
    """Stateful property test for WatchdogSupervisorMachine transitions."""

    def __init__(self) -> None:
        super().__init__()
        self.fsm = WatchdogSupervisorMachine()

    @precondition(lambda self: self.fsm.initializing.is_active)
    @rule()
    def start_healthy(self) -> None:
        self.fsm.start_healthy()
        assert self.fsm.healthy.is_active

    @precondition(lambda self: self.fsm.healthy.is_active)
    @rule()
    def degrade(self) -> None:
        self.fsm.degrade()
        assert self.fsm.degraded.is_active

    @precondition(lambda self: self.fsm.degraded.is_active)
    @rule()
    def recover(self) -> None:
        self.fsm.recover()
        assert self.fsm.healthy.is_active

    @precondition(lambda self: self.fsm.healthy.is_active or self.fsm.degraded.is_active)
    @rule()
    def trip_inhibit(self) -> None:
        self.fsm.trip_inhibit()
        assert self.fsm.critical_inhibit.is_active

    @rule()
    def stop(self) -> None:
        self.fsm.stop()
        assert self.fsm.shutdown.is_active


TestWatchdogSupervisorFSM = WatchdogSupervisorStateMachine.TestCase
