"""Tests for daemon metrics publisher."""

from __future__ import annotations

import asyncio
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anyio
from hypothesis import given, strategies as st
import pytest
from mcubridge.metrics import (
    publish_bridge_snapshots,
    publish_metrics,
)
from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2
from mcubridge.protocol import protocol
from mcubridge.config.settings import RuntimeConfig
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState
from mcubridge.transport.serial import SerialTransport
from pytest_mock import MockerFixture


async def test_publish_metrics_publishes_snapshot(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    """Verify that publish_metrics enqueues protobuf DaemonMetrics telemetry."""
    event = asyncio.Event()
    captured: dict[str, cloud_gateway_pb2.CloudQueuedPublish] = {}

    async def fake_enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        captured["message"] = message
        event.set()

    runtime_state.cloud_spool_degraded = True
    runtime_state.cloud_spool_failure_reason = "disk-full"
    runtime_state.watchdog_enabled = True
    runtime_state.watchdog_interval = 7.5
    runtime_state.file_storage_limit_rejections = 1

    runtime_state.cloud_topic_prefix = "test/prefix"

    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            fake_enqueue,
            interval=0.01,
            min_interval=0.01,
        )
    )
    with anyio.fail_after(0.5):
        await event.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    message = captured["message"]
    expected_topic = "test/prefix/evt/rpc.pb.SystemService/Metrics"

    assert message.topic_name == expected_topic
    decoded = mcu_wire_pb2.DaemonMetrics()
    decoded.ParseFromString(message.payload)
    assert decoded.cloud_spool_degraded
    assert decoded.cloud_spool_failure_reason == "disk-full"
    assert decoded.watchdog_enabled is True
    assert decoded.watchdog_interval == 7.5
    runtime_state.metrics.pw_transfer_reads = 2
    runtime_state.metrics.pw_transfer_bytes_read = 1024
    runtime_state.metrics.pw_transfer_failures = 1
    transfer_snapshot = runtime_state.build_metrics_snapshot()
    assert transfer_snapshot.pw_transfer_reads == 2
    assert transfer_snapshot.pw_transfer_bytes_read == 1024
    assert transfer_snapshot.pw_transfer_failures == 1


async def test_publish_metrics_includes_typed_mcu_pigweed_samples(
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCU pw_metric samples are carried in the daemon's typed telemetry snapshot."""
    monkeypatch.setattr(RuntimeState, "is_synchronized", property(lambda _self: True))
    event = asyncio.Event()
    captured: dict[str, cloud_gateway_pb2.CloudQueuedPublish] = {}

    async def fake_enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        captured["message"] = message
        event.set()

    async def read_metrics() -> dict[str, object]:
        return {"bridge.tx_frames": 19, "bridge.wcet_ms": 1.25, "bridge.enabled": True}

    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            fake_enqueue,
            interval=0.01,
            min_interval=0.01,
            mcu_metrics_reader=read_metrics,
        )
    )
    with anyio.fail_after(0.5):
        await event.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    decoded = mcu_wire_pb2.DaemonMetrics.FromString(captured["message"].payload)
    assert decoded.mcu_pigweed_metrics_status == "ok"
    samples = {sample.path: sample for sample in decoded.mcu_pigweed_metrics}
    assert samples["bridge.tx_frames"].int_value == 19
    assert samples["bridge.wcet_ms"].float_value == 1.25
    assert samples["bridge.enabled"].bool_value is True


async def test_publish_metrics_clears_mcu_samples_while_disconnected(
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnected links clear stale MCU samples without calling MetricService."""
    monkeypatch.setattr(RuntimeState, "is_synchronized", property(lambda _self: False))
    runtime_state.mcu_pigweed_metrics = {"bridge.stale_sample": 42}
    event = asyncio.Event()
    captured: list[cloud_gateway_pb2.CloudQueuedPublish] = []

    async def reader_must_not_run() -> dict[str, object]:
        raise AssertionError("MetricService must not run while the MCU link is disconnected")

    async def enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        captured.append(message)
        event.set()

    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            enqueue,
            interval=0.01,
            min_interval=0.01,
            mcu_metrics_reader=reader_must_not_run,
        )
    )
    try:
        with anyio.fail_after(1.0):
            await event.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    snapshot = mcu_wire_pb2.DaemonMetrics.FromString(captured[0].payload)
    assert snapshot.mcu_pigweed_metrics_status == "disconnected"
    assert not snapshot.mcu_pigweed_metrics
    assert not runtime_state.mcu_pigweed_metrics


def test_mcu_metric_snapshot_respects_nanopb_bounds(runtime_state: RuntimeState) -> None:
    """MCU metric samples stay within the Nanopb count and string bounds."""
    runtime_state.mcu_pigweed_metrics = {
        **{f"bridge.metric_{index:02d}": index for index in range(40)},
        "bridge.long_text": "x" * 100,
        "bridge.nan": float("nan"),
    }
    runtime_state.mcu_pigweed_metrics_status = "ok"

    snapshot = runtime_state.build_metrics_snapshot()

    assert len(snapshot.mcu_pigweed_metrics) == 32
    assert snapshot.mcu_pigweed_metrics_status == "truncated"
    assert all(len(sample.path.encode("utf-8")) <= 96 for sample in snapshot.mcu_pigweed_metrics)
    assert all(
        sample.WhichOneof("value") != "text_value" or len(sample.text_value.encode("utf-8")) <= 64
        for sample in snapshot.mcu_pigweed_metrics
    )
    assert all(
        sample.WhichOneof("value") != "float_value" or math.isfinite(sample.float_value)
        for sample in snapshot.mcu_pigweed_metrics
    )


def test_mcu_metric_snapshot_truncates_strings_and_skips_nonfinite_values(
    runtime_state: RuntimeState,
) -> None:
    """Nanopb string limits are enforced and NaN is not serialized as a metric."""
    runtime_state.mcu_pigweed_metrics = {
        "p" * 110: "x" * 100,
        "bridge.nan": float("nan"),
    }
    runtime_state.mcu_pigweed_metrics_status = "ok"

    snapshot = runtime_state.build_metrics_snapshot()

    assert len(snapshot.mcu_pigweed_metrics) == 1
    sample = snapshot.mcu_pigweed_metrics[0]
    assert len(sample.path.encode("utf-8")) == 96
    assert len(sample.text_value.encode("utf-8")) == 64
    assert sample.WhichOneof("value") == "text_value"


def test_mcu_metric_snapshot_truncates_utf8_on_codepoint_boundary(runtime_state: RuntimeState) -> None:
    """Nanopb byte limits never produce malformed UTF-8 strings."""
    runtime_state.mcu_pigweed_metrics = {
        "é" * 60: "界" * 30,
    }
    runtime_state.mcu_pigweed_metrics_status = "ok"

    snapshot = runtime_state.build_metrics_snapshot()

    sample = snapshot.mcu_pigweed_metrics[0]
    assert len(sample.path.encode("utf-8")) <= 96
    assert len(sample.text_value.encode("utf-8")) <= 64
    assert sample.path.encode("utf-8").decode("utf-8") == sample.path
    assert sample.text_value.encode("utf-8").decode("utf-8") == sample.text_value


async def test_publish_bridge_snapshots_emits_summary_and_handshake(
    runtime_state: RuntimeState, mocker: MockerFixture
) -> None:
    event = asyncio.Event()
    messages: list[cloud_gateway_pb2.CloudQueuedPublish] = []

    async def fake_enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        messages.append(message)
        if len(messages) >= 2:
            event.set()

    task = asyncio.create_task(
        publish_bridge_snapshots(
            runtime_state,
            fake_enqueue,
            summary_interval=0.01,
            handshake_interval=0.01,
            min_interval=0.01,
        )
    )
    with anyio.fail_after(0.5):
        await event.wait()
    task.cancel()
    with pytest.raises((asyncio.CancelledError, BaseExceptionGroup)):
        await task

    by_topic = {message.topic_name: message.payload for message in messages}
    bridge_topic = f"{protocol.CLOUD_DEFAULT_TOPIC_PREFIX}/evt/rpc.pb.SystemService/BridgeSnapshot"
    handshake_topic = f"{protocol.CLOUD_DEFAULT_TOPIC_PREFIX}/evt/rpc.pb.SystemService/HandshakeSnapshot"
    assert bridge_topic in by_topic
    assert handshake_topic in by_topic
    bridge_snap = cloud_gateway_pb2.BridgeSnapshot.FromString(by_topic[bridge_topic])
    handshake_snap = cloud_gateway_pb2.HandshakeSnapshot.FromString(by_topic[handshake_topic])
    assert bridge_snap.serial_link.synchronised is True
    assert handshake_snap.synchronised is True


async def test_publish_bridge_snapshots_noop_when_disabled(
    runtime_state: RuntimeState,
) -> None:
    messages: list[cloud_gateway_pb2.CloudQueuedPublish] = []

    async def fake_enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        messages.append(message)

    task = asyncio.create_task(
        publish_bridge_snapshots(
            runtime_state,
            fake_enqueue,
            summary_interval=0.0,
            handshake_interval=0.0,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert messages == []


async def test_emit_bridge_snapshot_error_paths(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    import mcubridge.metrics

    emit_fn = mcubridge.metrics.emit_bridge_snapshot
    mock_log = mocker.patch("mcubridge.metrics.logger.error")
    mock_critical = mocker.patch("mcubridge.metrics.logger.critical")

    async def _failing_enqueue(_: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        raise OSError("Disk full")

    # OSError in enqueue is caught and logged as error
    await emit_fn(runtime_state, _failing_enqueue, flavor="summary")
    assert mock_log.call_count == 1

    # AttributeError in snapshot emission is caught and logged as critical
    async def _attr_error_enqueue(_: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        raise AttributeError("Corrupted snapshot")

    await emit_fn(runtime_state, _attr_error_enqueue, flavor="summary")
    assert mock_log.call_count == 1
    assert mock_critical.call_count == 1


async def test_publish_metrics_oserror_recovery(runtime_state: RuntimeState) -> None:
    calls = 0

    async def _failing_enqueue(_: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        nonlocal calls
        calls += 1
        raise OSError("Transient IO failure")

    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            _failing_enqueue,
            interval=0.01,
            min_interval=0.01,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls >= 1


async def test_publish_bridge_snapshots_loop_error_recovery(runtime_state: RuntimeState) -> None:
    calls = 0

    async def _failing_enqueue(_: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("Loop IO failure")

    task = asyncio.create_task(
        publish_bridge_snapshots(
            runtime_state,
            _failing_enqueue,
            summary_interval=0.01,
            handshake_interval=0.01,
            min_interval=0.01,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls >= 1


async def test_emit_bridge_snapshot_attribute_error(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    from collections.abc import Awaitable, Callable
    import mcubridge.metrics as metrics_mod

    enqueue = AsyncMock()
    bad_state = MagicMock(spec=RuntimeState)
    bad_state.build_bridge_snapshot.side_effect = AttributeError("Missing attr")
    emit_snapshot: Callable[..., Awaitable[None]] = metrics_mod.emit_bridge_snapshot
    await emit_snapshot(bad_state, enqueue, flavor="summary")
    assert enqueue.call_count == 0


async def test_publish_bridge_snapshots_missing_intervals(runtime_state: RuntimeState) -> None:
    calls = 0

    async def _dummy_enqueue(_: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        nonlocal calls
        calls += 1

    # Branch 1: summary_interval is 0.0 (disabled), handshake_interval is provided
    task1 = asyncio.create_task(
        publish_bridge_snapshots(
            runtime_state,
            _dummy_enqueue,
            summary_interval=0.0,
            handshake_interval=0.01,
            min_interval=0.01,
        )
    )
    await asyncio.sleep(0.03)
    task1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task1
    assert calls >= 1

    # Branch 2: summary_interval is provided, handshake_interval is 0.0 (disabled)
    calls = 0
    task2 = asyncio.create_task(
        publish_bridge_snapshots(
            runtime_state,
            _dummy_enqueue,
            summary_interval=0.01,
            handshake_interval=0.0,
            min_interval=0.01,
        )
    )
    await asyncio.sleep(0.03)
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2
    assert calls >= 1


async def test_mcu_metric_reader_errors_are_reported_without_stale_samples(
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed MCU sample clears stale values and publishes an explicit status."""
    monkeypatch.setattr(RuntimeState, "is_synchronized", property(lambda _self: True))
    runtime_state.mcu_pigweed_metrics = {"bridge.old_sample": 99}
    event = asyncio.Event()
    captured: list[cloud_gateway_pb2.CloudQueuedPublish] = []

    async def failing_reader() -> dict[str, object]:
        raise ConnectionError("MCU link dropped during MetricService.Get")

    async def enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        captured.append(message)
        event.set()

    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            enqueue,
            interval=0.01,
            min_interval=0.01,
            mcu_metrics_reader=failing_reader,
        )
    )
    try:
        with anyio.fail_after(1.5):
            await event.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(captured) == 1
    snapshot = mcu_wire_pb2.DaemonMetrics.FromString(captured[0].payload)
    assert snapshot.mcu_pigweed_metrics_status == "ConnectionError"
    assert not snapshot.mcu_pigweed_metrics
    assert "bridge.old_sample" not in runtime_state.mcu_pigweed_metrics


def test_log_and_transfer_counters_are_preserved_in_metrics_snapshot(
    runtime_state: RuntimeState,
) -> None:
    """The consolidated daemon snapshot exports pw_log and pw_transfer outcomes."""
    runtime_state.metrics.pw_log_frames_received = 11
    runtime_state.metrics.pw_log_detokenize_failures = 2
    runtime_state.metrics.pw_transfer_reads = 3
    runtime_state.metrics.pw_transfer_writes = 4
    runtime_state.metrics.pw_transfer_bytes_read = 128
    runtime_state.metrics.pw_transfer_bytes_written = 256
    runtime_state.metrics.pw_transfer_failures = 5
    runtime_state.metrics.pw_transfer_aborts = 6
    runtime_state.metrics.pw_transfer_duration_ms = 17.5

    snapshot = runtime_state.build_metrics_snapshot()

    assert snapshot.pw_log_frames_received == 11
    assert snapshot.pw_log_detokenize_failures == 2
    assert snapshot.pw_transfer_reads == 3
    assert snapshot.pw_transfer_writes == 4
    assert snapshot.pw_transfer_bytes_read == 128
    assert snapshot.pw_transfer_bytes_written == 256
    assert snapshot.pw_transfer_failures == 5
    assert snapshot.pw_transfer_aborts == 6
    assert snapshot.pw_transfer_duration_ms == 17.5


async def test_mcu_metric_service_to_daemon_cloud_enqueue_pipeline(
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real SerialTransport reader through BridgeService cloud enqueue."""
    from mcubridge.transport import serial as serial_module

    monkeypatch.setattr(RuntimeState, "is_synchronized", property(lambda _self: True))

    def fake_parse_metrics(
        _rpcs: Any,
        _detokenizer: Any,
        _timeout: Any,
    ) -> dict[str, dict[str, int | float | bool]]:
        return {"bridge": {"tx_frames": 23, "wcet_us": 4.5, "ready": True}}

    monkeypatch.setattr(serial_module.metric_parser, "parse_metrics", fake_parse_metrics)
    runtime_state.cloud_topic_prefix = "integration/prefix"
    config = RuntimeConfig()
    transport = SerialTransport(config, runtime_state, None)
    serial_port = MagicMock()
    serial_port.is_open = True
    transport.serial = serial_port

    published: list[cloud_gateway_pb2.CloudQueuedPublish] = []
    event = asyncio.Event()

    async def cloud_publisher(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        published.append(message)
        event.set()

    service = BridgeService(
        config,
        runtime_state,
        transport,
        cloud_publisher=cloud_publisher,
    )
    transport.service = service
    task = asyncio.create_task(
        publish_metrics(
            runtime_state,
            service.enqueue_cloud,
            interval=0.01,
            min_interval=0.01,
            mcu_metrics_reader=transport.read_mcu_pigweed_metrics,
        )
    )
    try:
        with anyio.fail_after(1.5):
            await event.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        service.cleanup()

    assert len(published) == 1
    assert published[0].topic_name == "integration/prefix/evt/rpc.pb.SystemService/Metrics"
    decoded = mcu_wire_pb2.DaemonMetrics.FromString(published[0].payload)
    samples = {sample.path: sample for sample in decoded.mcu_pigweed_metrics}
    assert decoded.mcu_pigweed_metrics_status == "ok"
    assert samples["bridge.tx_frames"].int_value == 23
    assert samples["bridge.wcet_us"].float_value == 4.5
    assert samples["bridge.ready"].bool_value is True


@given(
    tx=st.integers(min_value=0, max_value=10_000),
    ready=st.booleans(),
    status=st.sampled_from(["ok", "degraded", "offline"]),
)
def test_daemon_metrics_protobuf_roundtrip_property(tx: int, ready: bool, status: str) -> None:
    msg = mcu_wire_pb2.DaemonMetrics(
        mcu_pigweed_metrics_status=status,
        mcu_pigweed_metrics=[
            mcu_wire_pb2.PigweedMetricSample(path="bridge.tx_frames", int_value=tx),
            mcu_wire_pb2.PigweedMetricSample(path="bridge.ready", bool_value=ready),
        ],
    )
    decoded = mcu_wire_pb2.DaemonMetrics.FromString(msg.SerializeToString())
    samples = {s.path: s for s in decoded.mcu_pigweed_metrics}
    assert decoded.mcu_pigweed_metrics_status == status
    assert samples["bridge.tx_frames"].int_value == tx
    assert samples["bridge.ready"].bool_value is ready
