"""Exhaustive tests for runtime service lifecycle, MQTT routing, and error branches."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock

from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2 as pb
import asyncio
from hypothesis import given, settings, strategies as st
import pytest
from mcubridge.config.settings import RuntimeConfig
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.transport.serial import SerialTransport


def _make_config() -> RuntimeConfig:
    return RuntimeConfig(
        allowed_commands=("echo", "ls"),
        serial_shared_secret=b"testsharedsecret",
        allow_non_tmp_paths=True,
    )


@pytest.fixture
def runtime_setup() -> tuple[BridgeService, RuntimeState, AsyncMock]:
    cfg = _make_config()
    state = create_runtime_state(cfg)
    mock_serial = AsyncMock(spec=SerialTransport)
    service = BridgeService(cfg, state, mock_serial)
    return service, state, mock_serial


async def test_on_serial_connected_and_disconnected(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, serial = runtime_setup
    serial.invoke_rpc.return_value = pb.VersionResponse(major=1, minor=0, patch=0)

    class FakeHandshake:
        async def synchronize(self) -> None:
            state.connection_fsm.synchronize()

        def clear_handshake_expectations(self) -> None:
            pass

    service.handshake = cast(Any, FakeHandshake())

    await service.on_serial_connected()
    assert state.is_connected is True
    assert state.is_synchronized is True
    assert state.mcu_version == (1, 0, 0)

    await service.on_serial_disconnected()
    assert not state.is_connected


@settings(max_examples=15)
@given(
    op=st.sampled_from(
        [
            "rpc.pb.SystemService/GetVersion",
            "rpc.pb.GpioService/DigitalRead",
            "rpc.pb.DataStoreService/Get",
        ]
    ),
    req_id=st.integers(min_value=1, max_value=255),
    payload=st.binary(max_size=16),
)
def test_handle_mcu_frame_pre_sync_denied(op: str, req_id: int, payload: bytes) -> None:
    cfg = _make_config()
    state = create_runtime_state(cfg)
    serial = AsyncMock(spec=SerialTransport)
    service = BridgeService(cfg, state, serial)
    assert not state.is_synchronized

    asyncio.run(service.handle_mcu_frame(op, req_id, payload))
    serial.invoke_rpc.assert_not_called()
    serial.send_rpc_message.assert_not_called()


async def test_handle_mcu_frame_handshake_routing(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = runtime_setup
    mock_sync_resp = AsyncMock(return_value=True)
    service.mcu_registry["rpc.pb.SystemService/LinkSync"] = mock_sync_resp

    sync_pb = pb.LinkSync(nonce=b"123456789012", tag=b"tag")
    await service.handle_mcu_frame("rpc.pb.SystemService/LinkSync", 1, sync_pb.SerializeToString())
    mock_sync_resp.assert_awaited_once()


async def test_handle_mcu_frame_rpc_handlers(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, serial = runtime_setup
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    serial.send_rpc_message.return_value = True

    # 1. MCU Mailbox Push (triggers enqueue_cloud_publish & acknowledge)
    mock_pub = AsyncMock()
    service.cloud_publisher = mock_pub
    mock_incoming = AsyncMock()
    state.mailbox_incoming_queue = mock_incoming
    req_mb = pb.MailboxPush(data=b"test_payload")
    await service.handle_mcu_frame("rpc.pb.MailboxService/Push", 10, req_mb.SerializeToString())
    mock_pub.assert_awaited()
    mock_incoming.append.assert_awaited_once_with(b"test_payload")

    # 2. MCU Datastore Put
    mock_cache = AsyncMock()
    mock_cache.get.return_value = b"25.5"
    state.datastore_cache = mock_cache
    req_ds = pb.DatastorePut(key="temp", value=b"25.5")
    await service.handle_mcu_frame("rpc.pb.DataStoreService/Put", 11, req_ds.SerializeToString())
    assert state.datastore_cache is not None
    assert await state.datastore_cache.get("temp") == b"25.5"
    mock_cache.set.assert_awaited_once_with("temp", b"25.5")

    # 3. MCU Mailbox Processed
    mock_pub.reset_mock()
    mb_proc = pb.MailboxProcessed(message_id=12)
    await service.handle_mcu_frame("rpc.pb.MailboxService/Processed", 12, mb_proc.SerializeToString())
    mock_pub.assert_awaited()


async def test_execute_rpc_routing(runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock]) -> None:
    service, state, serial = runtime_setup
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    serial.invoke_rpc.return_value = True
    serial.send_console.return_value = True

    # Console input queue
    state.console_to_mcu_queue.append(b"help\n")
    await service.flush_console_queue()
    assert len(state.console_to_mcu_queue) == 0  # Should be flushed immediately to serial
    serial.send_console.assert_awaited()

    # Mailbox write RPC
    await service.execute_rpc(
        "rpc.pb.MailboxService/Push",
        pb.MailboxPush(data=b"ping").SerializeToString(),
    )
    serial.invoke_rpc.assert_awaited()


async def test_enqueue_cloud_spool_and_flush(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = runtime_setup

    # Enqueue when disconnected triggers spooling
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name="mcu/test",
        payload=b"spooled_data",
    )
    await service.enqueue_cloud(msg)
    spool = service.cloud_spool
    assert spool is not None
    assert len(spool) >= 1

    # Drain spool
    popped_bytes = await spool.popleft()
    popped_msg = cloud_gateway_pb2.CloudQueuedPublish.FromString(popped_bytes)
    assert popped_msg.topic_name == "mcu/test"
    assert popped_msg.payload == b"spooled_data"
