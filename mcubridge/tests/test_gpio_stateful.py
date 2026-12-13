"""SIL-2 stateful property testing for GpioService pin subscriptions and telemetry."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import hypothesis.stateful as h_stateful
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2
from mcubridge.protocol.protocol import MIN_PIN_INTERVAL_MS, topic_path
from mcubridge.services.gpio import GpioService

run_state_machine_as_test: Callable[[type[RuleBasedStateMachine]], None] = cast(
    Any, h_stateful
).run_state_machine_as_test


class _FakeSerial:
    def __init__(self) -> None:
        self.accept_rpc = True
        self.cancel_calls = 0
        self.rpcs = SimpleNamespace(
            rpc=SimpleNamespace(
                pb=SimpleNamespace(
                    GpioService=SimpleNamespace(SubscribePins="SubscribePins"),
                ),
            ),
        )

    async def invoke_rpc(self, _method: Any, _req: Any) -> bool:
        return self.accept_rpc

    def cancel_pin_stream(self) -> None:
        self.cancel_calls += 1


class _FakeGpioRuntime:
    def __init__(self) -> None:
        self.serial: _FakeSerial | None = _FakeSerial()
        self.state: Any = SimpleNamespace(
            is_connected=True,
            pin_subscriptions={},
            pin_events_count=0,
            cloud_topic_prefix="br",
        )
        self.enqueued: list[cloud_gateway_pb2.CloudQueuedPublish] = []

    async def enqueue_cloud(self, message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        self.enqueued.append(message)


class GpioSubscriptionStateMachine(RuleBasedStateMachine):
    """Behavioral model for GpioService pin subscription lifecycle and streaming events."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.runtime = _FakeGpioRuntime()
        self.service = GpioService(self.runtime)
        self.model_subs: dict[int, tuple[str, int, int, bool]] = {}
        self.model_events = 0

    def teardown(self) -> None:
        self.loop.close()
        super().teardown()

    @rule(
        pin=st.integers(min_value=0, max_value=16),
        mode=st.sampled_from(["INPUT", "OUTPUT", "INPUT_PULLUP"]),
        interval_ms=st.integers(min_value=0, max_value=2000),
        hysteresis=st.integers(min_value=0, max_value=64),
        enabled=st.booleans(),
    )
    def subscribe_pin(
        self,
        pin: int,
        mode: str,
        interval_ms: int,
        hysteresis: int,
        enabled: bool,
    ) -> None:
        result = self.loop.run_until_complete(
            self.service.subscribe_pin(
                pin=pin,
                mode=mode,
                interval_ms=interval_ms,
                hysteresis=hysteresis,
                enabled=enabled,
            )
        )
        serial = self.runtime.serial
        if serial is None or not self.runtime.state.is_connected:
            assert result["status"] == "error"
            return
        if enabled and interval_ms < MIN_PIN_INTERVAL_MS:
            assert result["status"] == "error"
            return
        if not serial.accept_rpc:
            assert result["status"] == "error"
            return

        assert result["status"] == "ok"
        if enabled:
            self.model_subs[pin] = (mode, interval_ms, hysteresis, True)
        else:
            self.model_subs.pop(pin, None)

    @rule(connected=st.booleans(), accept_rpc=st.booleans())
    def update_link_state(self, connected: bool, accept_rpc: bool) -> None:
        self.runtime.state.is_connected = connected
        if self.runtime.serial is not None:
            self.runtime.serial.accept_rpc = accept_rpc

    @rule()
    def resubscribe_pins(self) -> None:
        restored = self.loop.run_until_complete(self.service.resubscribe_pins())
        serial = self.runtime.serial
        if serial is None or not self.runtime.state.is_connected or not self.model_subs:
            assert restored == 0
            return
        active_count = sum(1 for sub in self.model_subs.values() if sub[3])
        if serial.accept_rpc:
            assert restored == active_count
            self.model_subs = {
                pin: (mode, interval, hyst, True)
                for pin, (mode, interval, hyst, active) in self.model_subs.items()
            }
        else:
            assert restored == 0
            self.model_subs = {
                pin: (mode, interval, hyst, False)
                for pin, (mode, interval, hyst, _active) in self.model_subs.items()
            }

    @rule(event=st.from_type(mcu_wire_pb2.PinUpdateEvent))
    def handle_pin_update_event(self, event: mcu_wire_pb2.PinUpdateEvent) -> None:
        self.loop.run_until_complete(self.service.handle_pin_update_event(event))
        self.model_events += 1
        expected_topic = topic_path("br", "evt", "rpc.pb.GpioService", "PinUpdateEvent", str(event.pin))
        assert self.runtime.enqueued[-1].topic_name == expected_topic
        assert self.runtime.enqueued[-1].payload == str(event.value).encode("utf-8")

    @invariant()
    def verify_gpio_invariants(self) -> None:
        assert set(self.runtime.state.pin_subscriptions.keys()) == set(self.model_subs.keys())
        assert self.runtime.state.pin_events_count == self.model_events
        assert len(self.runtime.enqueued) == self.model_events


def test_gpio_subscription_state_machine() -> None:
    """Run stateful property tests for GpioService subscriptions and telemetry."""
    run_state_machine_as_test(GpioSubscriptionStateMachine)
