"""Unit tests verifying Pure Telemetry Push mode without local HTTP WSGI server (SIL-2)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2
import pytest
from mcubridge.config.settings import RuntimeConfig
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState, create_runtime_state


def _make_config() -> RuntimeConfig:
    return RuntimeConfig(
        allowed_commands=("echo", "ls"),
        serial_shared_secret=b"testsharedsecret",
        allow_non_tmp_paths=True,
    )


@pytest.fixture
def test_config() -> RuntimeConfig:
    return _make_config()


@pytest.fixture
def mock_bridge_state(test_config: RuntimeConfig) -> RuntimeState:
    return create_runtime_state(test_config)


@pytest.mark.parametrize(
    ("topic_name", "telemetry_field"),
    [
        ("br/evt/rpc.pb.SystemService/Metrics", "daemon_metrics_blob"),
        ("br/evt/rpc.pb.SystemService/SystemStatus", "system_status_blob"),
        ("br/evt/rpc.pb.SystemService/BridgeSnapshot", "bridge_snapshot_blob"),
        ("br/evt/rpc.pb.SystemService/HandshakeSnapshot", "handshake_snapshot_blob"),
        ("br/evt/rpc.pb.SystemService/StatusReport", "event_blob"),
        ("br/other/topic", "event_blob"),
    ],
)
async def test_pure_telemetry_push_mode(
    topic_name: str,
    telemetry_field: str,
    test_config: RuntimeConfig,
    mock_bridge_state: RuntimeState,
) -> None:
    """Validate that BridgeService operates in Pure Telemetry Push mode without local HTTP exporter."""
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())

    # Verify daemon does not maintain a local HTTP exporter
    assert not hasattr(svc, "exporter")

    from collections.abc import Awaitable, Callable

    # Verify telemetry publication works directly via cloud RPC client
    svc.cloud_rpc_client = MagicMock()
    mock_writer = MagicMock()
    mock_writer.drain = AsyncMock()
    svc.cloud_writer = mock_writer
    svc.send_cloud_telemetry = AsyncMock(return_value=True)

    metrics = mcu_wire_pb2.DaemonMetrics(cloud_queue_depth=0, cloud_dropped_messages=10)
    payload = metrics.SerializeToString() if telemetry_field == "daemon_metrics_blob" else b"telemetry-payload"
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=topic_name,
        payload=payload,
    )

    publish_cloud_msg: Callable[[cloud_gateway_pb2.CloudQueuedPublish], Awaitable[bool]] = svc.publish_cloud_message
    published = await publish_cloud_msg(msg)
    assert published is True

    svc.send_cloud_telemetry.assert_awaited_once()
    assert svc.send_cloud_telemetry.await_args is not None
    kwargs = svc.send_cloud_telemetry.await_args.kwargs
    assert kwargs.get(telemetry_field) == payload
    if telemetry_field == "daemon_metrics_blob":
        status_msg = cloud_gateway_pb2.SystemStatus.FromString(kwargs["system_status_blob"])
        assert status_msg.uptime_seconds >= 0.0
    elif telemetry_field == "event_blob":
        assert kwargs.get("event_topic") == topic_name


async def test_send_cloud_telemetry_rejects_oversized_blob(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    """Gateway telemetry fields are bounded to the server-side Nanopb limit."""
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    svc.cloud_writer.drain = AsyncMock()

    assert await svc.send_cloud_telemetry(daemon_metrics_blob=b"x" * 2049) is False
    assert await svc.send_cloud_telemetry(event_topic="t" * 129, event_blob=b"ok") is False
    assert await svc.send_cloud_telemetry(event_topic="br/evt/test", event_blob=b"x" * 2049) is False
    svc.cloud_rpc_client.channel.assert_not_called()
    svc.cleanup()
