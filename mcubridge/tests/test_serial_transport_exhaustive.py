"""Exhaustive tests for mcubridge.transport.serial module. [SIL-2]"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, PropertyMock

from hypothesis import given, strategies as st
import pytest
from pw_hdlc.encode import ui_frame
from mcubridge.config.settings import load_runtime_config
from mcubridge.protocol import mcu_wire_pb2 as pb
from mcubridge.protocol import protocol
from mcubridge.security.security import LinkCipher
from mcubridge.state.context import RuntimeState
from mcubridge.transport.serial import SerialTransport
from collections.abc import Awaitable, Callable
from typing import Any, cast
import serial
from pw_hdlc.decode import FrameDecoder
from serial import SerialException
from google.protobuf.message import Message as ProtobufMessage
from pytest_mock import MockerFixture
from mcubridge.config.settings import RuntimeConfig
from tests.rpc_packet_utils import encode_rpc_packet
from mcubridge.security.security import derive_link_keys
from mcubridge.transport.serial import decode_tokenized_log_payload
from mcubridge.services.runtime import BridgeService


@pytest.fixture
def mock_serial_setup() -> tuple[SerialTransport, RuntimeState, MagicMock]:
    config = load_runtime_config({"serial_port": "/dev/ttyMOCK", "serial_baud": 115200})
    state = RuntimeState()
    service = AsyncMock()
    transport = SerialTransport(config, state, service)

    mock_serial = MagicMock()
    mock_serial.baudrate = 115200
    mock_serial.read_until = MagicMock(return_value=b"")
    mock_serial.write = MagicMock(return_value=None)
    transport.serial = mock_serial
    state.serial_writer = mock_serial
    state.serial_tx_allowed.set()

    return transport, state, mock_serial


def _install_test_cipher(transport: SerialTransport) -> None:
    if transport.config.serial_shared_secret:
        nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
        transport.state.link_cipher = LinkCipher.for_host(
            transport.config.serial_shared_secret, nonce, bytes(range(16, 32))
        )


async def test_pw_transfer_client_is_shared_and_nonblocking(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = True
    instances: list[object] = []

    class FakeTransferManager:
        last_write: tuple[int, bytes, int] | None = None

        def __init__(self, service: object, *, max_chunk_size_bytes: int, **manager_options: object) -> None:
            self.service = service
            self.max_chunk_size_bytes = max_chunk_size_bytes
            self.manager_options = manager_options
            instances.append(self)

        def read(self, resource_id: int, *, initial_offset: int = 0) -> bytes:
            return f"{resource_id}:{initial_offset}".encode()

        def write(self, resource_id: int, data: bytes, *, initial_offset: int = 0) -> None:
            self.last_write = (resource_id, data, initial_offset)

    monkeypatch.setattr("mcubridge.transport.serial.PwTransferManager", FakeTransferManager)

    data = await transport.transfer_read(0x1001, offset=7)
    await transport.transfer_write(0x1001, b"data", offset=9)

    assert data == b"4097:7"
    assert len(instances) == 1
    manager = instances[0]
    assert isinstance(manager, FakeTransferManager)
    assert manager.max_chunk_size_bytes == 64
    assert manager.manager_options == {
        "default_response_timeout_s": 2.0,
        "initial_response_timeout_s": 5.0,
        "max_retries": 3,
        "max_lifetime_retries": 60,
    }
    assert manager.last_write == (0x1001, b"data", 9)


async def test_pw_transfer_cancellation_keeps_role_lock_until_worker_finishes(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = True
    worker_started = threading.Event()
    release_worker = threading.Event()
    writes: list[tuple[int, bytes]] = []

    class BlockingTransferManager:
        def __init__(self, _service: object, *, max_chunk_size_bytes: int, **_manager_options: object) -> None:
            assert max_chunk_size_bytes == 64

        def read(self, _resource_id: int, *, initial_offset: int = 0) -> bytes:
            assert initial_offset == 0
            worker_started.set()
            release_worker.wait(timeout=2.0)
            return b""

        def write(self, resource_id: int, data: bytes, *, initial_offset: int = 0) -> None:
            assert initial_offset == 0
            writes.append((resource_id, data))

    monkeypatch.setattr("mcubridge.transport.serial.PwTransferManager", BlockingTransferManager)

    first = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    first.cancel()
    second = asyncio.create_task(transport.transfer_write(0x1001, b"next"))
    await asyncio.sleep(0.05)
    first.cancel()  # A repeated cancellation must not release the transfer-role lock.
    await asyncio.sleep(0.05)
    assert not first.done()
    assert writes == []

    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert writes == [(0x1001, b"next")]


async def test_pw_transfer_cancellation_absorbs_worker_error_and_reraises_cancel(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = True
    worker_started = threading.Event()
    release_worker = threading.Event()

    class FailingTransferManager:
        def __init__(self, _service: object, **_manager_options: object) -> None:
            return None

        def read(self, _resource_id: int, *, initial_offset: int = 0) -> bytes:
            assert initial_offset == 0
            worker_started.set()
            release_worker.wait(timeout=2.0)
            raise RuntimeError("transfer aborted after cancel")

    monkeypatch.setattr("mcubridge.transport.serial.PwTransferManager", FailingTransferManager)

    task = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    task.cancel()
    await asyncio.sleep(0.01)
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_pw_transfer_session_reset_waits_for_worker_and_recreates_manager(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = True
    worker_started = threading.Event()
    release_worker = threading.Event()
    instances: list[object] = []

    class BlockingTransferManager:
        def __init__(self, _service: object, **_manager_options: object) -> None:
            instances.append(self)

        def read(self, _resource_id: int, *, initial_offset: int = 0) -> bytes:
            worker_started.set()
            release_worker.wait(timeout=2.0)
            return b"complete"

    monkeypatch.setattr("mcubridge.transport.serial.PwTransferManager", BlockingTransferManager)

    transfer = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    reset_method_name = "_reset_transfer_session"
    reset_transfer_session = getattr(transport, reset_method_name)
    reset = asyncio.create_task(reset_transfer_session())
    await asyncio.sleep(0.05)
    assert not reset.done()
    manager_attribute = "_transfer_manager"
    assert getattr(transport, manager_attribute) is instances[0]

    release_worker.set()
    assert await transfer == b"complete"
    await reset
    assert getattr(transport, manager_attribute) is None

    assert await transport.transfer_read(0x1001) == b"complete"
    assert len(instances) == 2
    assert instances[0] is not instances[1]


async def test_pw_transfer_rejects_disconnected_link(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = False

    with pytest.raises(ConnectionError, match="disconnected"):
        await transport.transfer_read(0x1001)


def _build_mock_transport() -> tuple[SerialTransport, RuntimeState, MagicMock]:
    config = load_runtime_config({"serial_port": "/dev/ttyMOCK", "serial_baud": 115200})
    state = RuntimeState()
    transport = SerialTransport(config, state, AsyncMock())
    mock_serial = MagicMock()
    mock_serial.baudrate = 115200
    mock_serial.read_until = MagicMock(return_value=b"")
    mock_serial.write = MagicMock(return_value=None)
    transport.serial = mock_serial
    state.serial_writer = mock_serial
    state.serial_tx_allowed.set()
    return transport, state, mock_serial


@given(baudrate=st.integers(min_value=1200, max_value=2000000))
def test_switch_local_baudrate_failure(baudrate: int) -> None:
    transport, _state, mock_serial = _build_mock_transport()
    type(mock_serial).baudrate = PropertyMock(side_effect=OSError("Baudrate error"))

    with pytest.raises(RuntimeError, match="UART access failed"):
        transport.switch_local_baudrate(baudrate)


async def test_read_loop_decode_error(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
) -> None:
    transport, state, mock_serial = mock_serial_setup

    # First call returns invalid HDLC packet + delimiter, second raises CancelledError to end loop
    mock_serial.read_until.side_effect = [
        b"\x7e\xff\xff\x7e",
        asyncio.CancelledError(),
    ]

    read_loop_fn = transport.read_loop
    with pytest.raises(asyncio.CancelledError):
        await read_loop_fn(mock_serial)
    assert state.serial_decode_errors >= 1


async def test_read_loop_crc_error_recovery(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
) -> None:
    transport, _state, mock_serial = mock_serial_setup

    # Invalid CRC on HDLC frame
    bad_frame = b"\x7e\x01\x03" + b"x" * 20 + b"\x12\x34\x56\x78\x7e"

    mock_serial.read_until.side_effect = [
        bad_frame,
        asyncio.CancelledError(),
    ]

    read_loop_fn = transport.read_loop
    with pytest.raises(asyncio.CancelledError):
        await read_loop_fn(mock_serial)
    assert transport.consecutive_crc_errors == 1


@given(payload=st.binary(min_size=1, max_size=64))
def test_read_loop_valid_frame_dispatch(payload: bytes) -> None:
    transport, _state, mock_serial = _build_mock_transport()
    hdlc_frame = ui_frame(protocol.HDLC_ADDRESS_CONSOLE, payload)
    mock_serial.read_until.side_effect = [hdlc_frame, asyncio.CancelledError()]

    async def _run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await transport.read_loop(mock_serial)

    asyncio.run(_run())
    assert transport.consecutive_crc_errors == 0


async def test_send_rpc_message_success(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    _install_test_cipher(transport)
    mock_serial.is_open = True

    res = await transport.send_rpc_message(operation="rpc.pb.SystemService/GetVersion", payload=pb.SubscribeRequest())
    assert res is True
    assert mock_serial.write.call_count == 1
    written_data = mock_serial.write.call_args[0][0]
    assert written_data.endswith(protocol.FRAME_DELIMITER)


async def test_send_rpc_message_write_error(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    _install_test_cipher(transport)
    mock_serial.is_open = True
    mock_serial.write.side_effect = OSError("Write failed")

    res = await transport.send_rpc_message(operation="rpc.pb.SystemService/GetVersion", payload=pb.SubscribeRequest())
    assert res is False


async def test_pw_metric_repeated_cancellation_keeps_worker_lock(
    mock_serial_setup: tuple[SerialTransport, RuntimeState, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport, _state, mock_serial = mock_serial_setup
    mock_serial.is_open = True
    worker_started = threading.Event()
    release_worker = threading.Event()
    calls = 0
    active = 0
    max_active = 0

    def blocking_parse_metrics(*_args: object) -> dict[str, object]:
        nonlocal calls, active, max_active
        calls += 1
        active += 1
        max_active = max(max_active, active)
        try:
            if calls == 1:
                worker_started.set()
                release_worker.wait(timeout=2.0)
            return {}
        finally:
            active -= 1

    monkeypatch.setattr(
        "mcubridge.transport.serial.metric_parser.parse_metrics",
        blocking_parse_metrics,
    )

    first = asyncio.create_task(transport.read_mcu_pigweed_metrics())
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    first.cancel()
    await asyncio.sleep(0.02)
    first.cancel()
    second = asyncio.create_task(transport.read_mcu_pigweed_metrics())
    await asyncio.sleep(0.05)

    assert not first.done()
    assert calls == 1
    assert max_active == 1

    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == {}
    assert calls == 2
    assert max_active == 1


# --- Consolidated from test_transport_serial_coverage_surgical.py ---


@given(
    msg=st.from_regex(r"[a-z0-9_]{3,20}", fullmatch=True),
    raw=st.binary(min_size=1, max_size=16).map(lambda data: b"\xff" + data),
)
def test_decode_tokenized_log_payload_without_failure_callback(msg: str, raw: bytes) -> None:
    class FailedDetokenizedMessage:
        def ok(self) -> bool:
            return False

        def __str__(self) -> str:
            return msg

    class FailedDetokenizer:
        def detokenize(self, _data: bytes) -> FailedDetokenizedMessage:
            return FailedDetokenizedMessage()

    assert decode_tokenized_log_payload(raw, cast(Any, FailedDetokenizer())) == msg


async def test_switch_local_baudrate_failure_raises(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    type(mock_serial).baudrate = PropertyMock(side_effect=AttributeError("No baudrate attr"))
    transport.serial = mock_serial

    switch_local_baudrate: Callable[[int], None] = transport.switch_local_baudrate
    with pytest.raises(RuntimeError, match="UART access failed"):
        switch_local_baudrate(115200)


async def test_toggle_dtr_exception_handled(
    mock_config: RuntimeConfig, mock_state: RuntimeState, monkeypatch: Any
) -> None:
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    monkeypatch.setattr("time.sleep", MagicMock())
    transport = SerialTransport(mock_config, mock_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    type(mock_serial).dtr = PropertyMock(side_effect=SerialException("DTR failed"))
    transport.serial = mock_serial

    toggle_dtr: Callable[[], Awaitable[None]] = transport.toggle_dtr
    await toggle_dtr()
    assert transport.serial is mock_serial


async def test_read_loop_data_flow(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.read_until.side_effect = [
        b"~",
        OSError("Done"),
    ]

    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    assert mock_serial.read_until.call_count == 2


async def test_read_loop_generic_exception(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.read_until.side_effect = OSError("Read hardware error")

    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    mock_serial.read_until.assert_called_once_with(protocol.FRAME_DELIMITER, protocol.MAX_SERIAL_FRAME_BYTES)


async def test_stop_sets_event_and_closes_serial(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    transport.serial = mock_serial

    await transport.stop()

    stop_event = transport.stop_event
    assert stop_event.is_set()
    mock_serial.close.assert_called_once()


async def test_send_rpc_message_no_serial(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    transport.serial = None
    ok = await transport.send_rpc_message("rpc.pb.SystemService/GetVersion", pb.SubscribeRequest())
    assert ok is False


async def test_check_baudrate_fallback_triggers(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    transport.consecutive_crc_errors = mock_config.serial_fallback_threshold - 1

    check_fallback: Callable[[], Awaitable[None]] = transport.check_baudrate_fallback
    await check_fallback()
    assert transport.consecutive_crc_errors == 0


async def test_logging_not_debug_branches(
    mock_config: RuntimeConfig, mock_state: RuntimeState, mocker: MockerFixture
) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(mock_config.serial_shared_secret, nonce, bytes(range(16, 32)))
    transport.state.link_cipher = LinkCipher(host_to_mcu, mcu_to_host)
    mcu_cipher = LinkCipher(mcu_to_host, host_to_mcu)
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=10)
    mock_serial.flush = MagicMock()
    transport.serial = mock_serial

    mocker.patch("mcubridge.transport.serial.logger.is_enabled_for", return_value=False)
    # 1. send_rpc_message when logger is not debug
    ok = await transport.send_rpc_message("rpc.pb.SystemService/GetVersion", pb.SubscribeRequest())
    assert ok is True

    # 2. feed_data when logger is not debug
    payload = pb.VersionResponse(major=2, minor=8, patch=8)
    cleartext = ui_frame(
        protocol.HDLC_ADDRESS_RPC,
        encode_rpc_packet("rpc.pb.SystemService/GetVersion", payload, call_id=1),
    )
    frame = next(iter(FrameDecoder().process(cleartext)))
    encoded = ui_frame(
        protocol.HDLC_ADDRESS_RPC,
        mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, frame.data),
    )
    await transport.feed_data(encoded)
    assert mock_state.metrics.serial_bytes_received > 0


async def test_feed_data_uninitialized_protobuf(
    mock_config: RuntimeConfig, mock_state: RuntimeState, mocker: MockerFixture
) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    mock_proto = MagicMock(spec=ProtobufMessage)
    mock_proto.IsInitialized.return_value = False

    fake_spec = protocol.OperationSpec(
        name="fake",
        service_id=0x1000,
        method_id=0x2000,
        response_type=cast(Any, MagicMock(return_value=mock_proto)),
    )

    mocker.patch.dict(protocol.BY_RPC, {(0x1000, 0x2000): fake_spec})

    encoded = ui_frame(
        protocol.HDLC_ADDRESS_RPC,
        encode_rpc_packet((0x1000, 0x2000), b"dummy_payload", call_id=1, channel_id=1),
    )
    initial_errors = mock_state.serial_decode_errors
    await transport.feed_data(encoded)
    assert mock_state.serial_decode_errors == initial_errors + 1


async def test_connect_and_run_negotiation_failure(
    mock_config: RuntimeConfig, mock_state: RuntimeState, mocker: MockerFixture
) -> None:
    mock_config.serial_baud = 115200
    mock_config.serial_safe_baud = 9600
    mock_config.serial_port = "/dev/ttyS0"
    transport = SerialTransport(mock_config, mock_state, None)

    mock_serial_obj = MagicMock(spec=serial.Serial)
    mock_serial_obj.is_open = True
    mock_serial_obj.dtr = True

    mocker.patch("serial.serial_for_url", return_value=mock_serial_obj)
    mocker.patch.object(transport, "toggle_dtr", new=AsyncMock())
    mocker.patch.object(transport, "negotiate_baudrate", new=AsyncMock(return_value=False))
    with pytest.raises(ConnectionError, match="Baudrate negotiation failed"):
        await transport.connect_and_run()


def test_serial_transport_negotiating_state(mock_config: RuntimeConfig, mock_state: RuntimeState) -> None:
    transport = SerialTransport(mock_config, mock_state, None)
    assert not transport.state.connection_fsm.negotiating_baud.is_active
    transport.state.connection_fsm.start_negotiating()
    assert transport.state.connection_fsm.negotiating_baud.is_active
    transport.state.connection_fsm.disconnect()
    assert not transport.state.connection_fsm.negotiating_baud.is_active


async def test_serial_log_channel_status_dispatch_and_close_errors(
    mock_config: RuntimeConfig, mock_state: RuntimeState
) -> None:
    """Cover HDLC log channel isolation, status-code RPC dispatch, and close error resilience."""
    import socket

    from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket

    from mcubridge.protocol.protocol import Status
    from mcubridge.services.runtime import BridgeService
    from mcubridge.transport.serial import close_serial_port

    mock_config.serial_shared_secret = b""
    service = AsyncMock(spec=BridgeService)
    transport = SerialTransport(mock_config, mock_state, service=service)

    # 1. HDLC log channel frames are consumed locally without invoking service.handle_mcu_frame
    await transport.feed_data(ui_frame(protocol.HDLC_ADDRESS_LOG, b"boot ok"))
    assert mock_state.metrics.serial_frames_received == 1
    service.handle_mcu_frame.assert_not_awaited()

    # 2. Unknown service_id with a known status-code method_id dispatches by status code
    status_pkt = RpcPacket(
        type=PacketType.REQUEST,
        channel_id=1,
        service_id=0xDEADBEEF,
        method_id=int(Status.INVALID_ARGUMENT.value),
        call_id=5,
    ).SerializeToString()
    await transport.feed_data(ui_frame(protocol.HDLC_ADDRESS_RPC, status_pkt))
    service.handle_mcu_frame.assert_awaited_once_with(int(Status.INVALID_ARGUMENT.value), 5, b"")

    # 3. close_serial_port tolerates OSError from raw socket shutdown and close
    class _FailingSocket(socket.socket):
        def shutdown(self, how: int, /) -> None:
            raise OSError(f"shutdown failed: {how}")

        def close(self) -> None:
            raise OSError("close failed")

    failing_sock = _FailingSocket()
    close_mock = MagicMock()

    class _FakeSerialWithSocket:
        _socket = failing_sock
        close = close_mock

    close_serial_port(cast(Any, _FakeSerialWithSocket()))
    close_mock.assert_called_once()
    socket.socket.close(failing_sock)

    # 4. stop() tolerates OSError raised while closing the serial handle
    failing_ser = MagicMock(spec=serial.Serial)
    failing_ser.close.side_effect = OSError("port close failed")
    transport.serial = failing_ser
    await transport.stop()
    assert transport.stop_event.is_set()
    failing_ser.close.assert_called_once()

    # 5. toggle_dtr() is a safe no-op when no serial handle is open
    transport.serial = None
    await transport.toggle_dtr()


# --- Consolidated from test_serial_chaos.py ---


def _make_transport() -> tuple[SerialTransport, RuntimeState]:
    config = RuntimeConfig(
        topic_prefix="br",
        serial_port="/dev/test",
        serial_shared_secret=b"secret1234",
        allow_non_tmp_paths=True,
    )
    state = RuntimeState(
        cloud_topic_prefix="br",
        allow_non_tmp_paths=True,
    )
    transport = SerialTransport(config, state, service=AsyncMock(spec=BridgeService))
    return transport, state


async def test_abrupt_disconnect_os_error() -> None:
    transport, _state = _make_transport()
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.read_until.side_effect = OSError("hardware disconnect")

    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    assert mock_serial.read_until.call_count == 1


async def test_negotiation_failure_and_disconnect() -> None:
    transport, state = _make_transport()
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.read_until.side_effect = [b"invalid\x00", OSError("disconnect")]

    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    assert not state.is_connected
    assert mock_serial.read_until.call_count == 2


@given(corrupt_payload=st.binary(min_size=1, max_size=32).map(lambda b: b.replace(b"\x00", b"\x01")))
async def test_read_loop_corrupted_frame_resilience(corrupt_payload: bytes) -> None:
    transport, _state = _make_transport()
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    transport.serial = mock_serial

    valid_frame = ui_frame(protocol.HDLC_ADDRESS_RPC, encode_rpc_packet(0x01, b"ok", call_id=1))
    corrupt_frame = corrupt_payload + protocol.FRAME_DELIMITER

    call_count = 0

    def mock_read(_sep: bytes = protocol.FRAME_DELIMITER, _size: int | None = None) -> bytes:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return valid_frame
        if call_count == 2:
            return corrupt_frame
        transport.stop_event.set()
        return b""

    mock_serial.read_until.side_effect = mock_read

    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    assert call_count >= 2
    assert transport.state.serial_decode_errors >= 1


@given(init_seq=st.integers(0, protocol.UINT16_MAX))
async def test_tx_sequence_wrapping_isomorphism(init_seq: int) -> None:
    transport, state = _make_transport()
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=10)
    mock_serial.flush = MagicMock()
    transport.serial = mock_serial
    state.serial_tx_allowed.set()
    state.link_cipher = LinkCipher.for_host(
        transport.config.serial_shared_secret,
        bytes(range(protocol.HANDSHAKE_NONCE_LENGTH)),
        bytes(range(16, 32)),
    )
    transport.tx_sequence_id = init_seq
    result = await transport.send_rpc_message("rpc.pb.SystemService/GetVersion", pb.SubscribeRequest())
    assert result is True
    expected_seq = (init_seq + 1) & protocol.UINT16_MAX
    assert transport.tx_sequence_id == expected_seq
    assert mock_serial.write.call_count == 1
