"""Unit tests verifying Pure Telemetry Push mode without local HTTP WSGI server (SIL-2)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

from hypothesis import given, strategies as st
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import create_runtime_state


def _make_config() -> RuntimeConfig:
    return RuntimeConfig(
        allowed_commands=("echo", "ls"),
        serial_shared_secret=b"testsharedsecret",
        allow_non_tmp_paths=True,
    )


@given(
    topic_and_field=st.sampled_from(
        [
            ("br/evt/rpc.pb.SystemService/Metrics", "daemon_metrics_blob"),
            ("br/evt/rpc.pb.SystemService/SystemStatus", "system_status_blob"),
            ("br/evt/rpc.pb.SystemService/BridgeSnapshot", "bridge_snapshot_blob"),
            ("br/evt/rpc.pb.SystemService/HandshakeSnapshot", "handshake_snapshot_blob"),
            ("br/evt/rpc.pb.SystemService/StatusReport", "event_blob"),
            ("br/other/topic", "event_blob"),
        ]
    ),
    payload_seed=st.binary(min_size=1, max_size=128),
)
def test_pure_telemetry_push_mode(
    topic_and_field: tuple[str, str],
    payload_seed: bytes,
) -> None:
    """Validate that BridgeService operates in Pure Telemetry Push mode without local HTTP exporter."""
    topic_name, telemetry_field = topic_and_field

    async def _run() -> None:
        cfg = _make_config()
        state = create_runtime_state(cfg)
        svc = BridgeService(cfg, state, MagicMock())
        try:
            assert not hasattr(svc, "exporter")
            svc.cloud_rpc_client = MagicMock()
            mock_writer = MagicMock()
            mock_writer.drain = AsyncMock()
            svc.cloud_writer = mock_writer
            svc.send_cloud_telemetry = AsyncMock(return_value=True)

            metrics = mcu_wire_pb2.DaemonMetrics(cloud_queue_depth=0, cloud_dropped_messages=10)
            payload = metrics.SerializeToString() if telemetry_field == "daemon_metrics_blob" else payload_seed
            msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name=topic_name, payload=payload)

            publish_cloud_msg: Callable[[cloud_gateway_pb2.CloudQueuedPublish], Awaitable[bool]] = (
                svc.publish_cloud_message
            )
            assert await publish_cloud_msg(msg) is True
            svc.send_cloud_telemetry.assert_awaited_once()
            assert svc.send_cloud_telemetry.await_args is not None
            kwargs = svc.send_cloud_telemetry.await_args.kwargs
            assert kwargs.get(telemetry_field) == payload
            if telemetry_field == "daemon_metrics_blob":
                status_msg = cloud_gateway_pb2.SystemStatus.FromString(kwargs["system_status_blob"])
                assert status_msg.uptime_seconds >= 0.0
            elif telemetry_field == "event_blob":
                assert kwargs.get("event_topic") == topic_name
        finally:
            svc.cleanup()

    asyncio.run(_run())


@given(
    oversized_len=st.integers(min_value=2049, max_value=4096),
    oversized_topic_len=st.integers(min_value=129, max_value=256),
)
def test_send_cloud_telemetry_rejects_oversized_blob(
    oversized_len: int,
    oversized_topic_len: int,
) -> None:
    """Gateway telemetry fields are bounded to the server-side Nanopb limit."""

    async def _run() -> None:
        cfg = _make_config()
        state = create_runtime_state(cfg)
        svc = BridgeService(cfg, state, MagicMock())
        try:
            svc.cloud_rpc_client = MagicMock()
            svc.cloud_writer = MagicMock()
            svc.cloud_writer.drain = AsyncMock()

            assert await svc.send_cloud_telemetry(daemon_metrics_blob=b"x" * oversized_len) is False
            assert await svc.send_cloud_telemetry(event_topic="t" * oversized_topic_len, event_blob=b"ok") is False
            assert await svc.send_cloud_telemetry(event_topic="br/evt/test", event_blob=b"x" * oversized_len) is False
            svc.cloud_rpc_client.channel.assert_not_called()
        finally:
            svc.cleanup()

    asyncio.run(_run())
