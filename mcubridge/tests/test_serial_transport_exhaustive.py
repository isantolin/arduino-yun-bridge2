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
