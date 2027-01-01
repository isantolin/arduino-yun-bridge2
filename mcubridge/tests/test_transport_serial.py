import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import serial

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pw_hdlc.decode import FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_rpc import callback_client, ids as pw_ids, packets as pw_packets
from pw_rpc.client import Client as PwRpcClient
from pw_rpc.descriptors import Channel as PwRpcChannel
from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import mcu_wire_pb2 as pb
from tests.rpc_packet_utils import encode_rpc_packet
from mcubridge.protocol import protocol
from mcubridge.protocol.protocol import Status
from mcubridge.security.security import LinkCipher, derive_link_keys
from mcubridge.services.handshake import SerialHandshakeManager
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.transport.serial import SerialHandshakeFatal, SerialTransport, resolve_serial_url
from pytest_mock import MockerFixture


def _make_config() -> RuntimeConfig:
    import os
    import time

    fs_root = f".tmp_tests/mcubridge-test-fs-{os.getpid()}-{time.time_ns()}"
    f".tmp_tests/mcubridge-test-spool-{os.getpid()}-{time.time_ns()}"
    return RuntimeConfig(
        serial_port="/dev/ttyATH0",
        topic_prefix="br",
        allowed_commands=("*",),
        serial_shared_secret=b"secret123",
        file_system_root=fs_root,
        cloud_spool_dir="",
        allow_non_tmp_paths=True,
    )


def _install_link_cipher(config: RuntimeConfig, state: RuntimeState) -> LinkCipher:
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(config.serial_shared_secret, nonce, bytes(range(16, 32)))
    state.link_cipher = LinkCipher(host_to_mcu, mcu_to_host)
    return LinkCipher(mcu_to_host, host_to_mcu)


async def test_feed_data_crc_mismatch_reports_crc() -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        state.connection_fsm.connect()
        state.connection_fsm.synchronize()
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        transport = SerialTransport(config, state, service)

        # Invalid HDLC frame with bad FCS increments both decode and CRC counters
        bad_frame = b"\x7e\x01\x03" + b"x" * 20 + b"\x12\x34\x56\x78\x7e"
        await transport.feed_data(bad_frame)

        assert state.serial_decode_errors == 1
        assert state.metrics.serial_crc_errors == 1

        # Framing error (dangling escape) increments decode errors only, not CRC errors
        await transport.feed_data(b"\x7e\x7d\x7e")

        assert state.serial_decode_errors == 2
        assert state.metrics.serial_crc_errors == 1
    finally:
        state.cleanup()


@given(payload=st.binary(min_size=1, max_size=64))
async def test_feed_data_success_dispatches(payload: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        service.handle_mcu_frame = AsyncMock()

        mcu_cipher = _install_link_cipher(config, state)
        encoded = ui_frame(
            protocol.HDLC_ADDRESS_CONSOLE,
            mcu_cipher.encrypt(protocol.HDLC_ADDRESS_CONSOLE, payload),
        )
        transport = SerialTransport(config, state, service)
        await transport.feed_data(encoded)

        service.handle_mcu_frame.assert_awaited_once_with(
            "rpc.pb.ConsoleService/Write", 0, pb.ConsoleWrite(data=payload)
        )
    finally:
        state.cleanup()


@given(target_baud=st.sampled_from([9600, 19200, 38400, 57600, 115200, 230400, 460800]))
async def test_negotiate_baudrate_switches_local_baudrate(target_baud: int) -> None:
    config = _make_config()
    config.serial_baud = 230400
    config.serial_safe_baud = 115200
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        transport = SerialTransport(config, state, service)

        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.baudrate = config.serial_baud
        transport.serial = mock_serial
        with patch.object(transport, "invoke_rpc", AsyncMock(return_value=True)):
            assert await transport.negotiate_baudrate(target_baud)
            assert mock_serial.baudrate == target_baud
    finally:
        state.cleanup()


async def test_write_frame_debug_logs_unknown_command(
    mocker: MockerFixture,
) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        import mcubridge.transport.serial

        transport = SerialTransport(config, state, service)
        _install_link_cipher(config, state)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        mock_serial.write = MagicMock(return_value=10)
        mock_serial.flush = MagicMock()
        transport.serial = mock_serial

        mocker.patch.object(
            mcubridge.transport.serial.logger,
            "is_enabled_for",
            return_value=True,
        )
        seen: dict[str, str] = {}

        def mock_debug(msg: str, *args: Any) -> Any:
            return seen.setdefault("msg", msg % args)

        mocker.patch.object(
            mcubridge.transport.serial.logger,
            "debug",
            side_effect=mock_debug,
        )

        def mock_log(_lvl: int, msg: str, *args: Any) -> Any:
            return seen.setdefault("msg", msg % args)

        mocker.patch.object(
            mcubridge.transport.serial.logger,
            "log",
            side_effect=mock_log,
        )

        ok = await transport.send_rpc_message("rpc.pb.SystemService/GetVersion", pb.SubscribeRequest())
        assert ok
        assert mock_serial.write.called
        # Check that the operation identifier 254 (0xFE) is present in debug log
        assert "rpc.pb.SystemService/GetVersion" in seen.get("msg", "")
    finally:
        state.cleanup()


@given(payload=st.binary(min_size=1, max_size=64))
async def test_write_frame_returns_false_on_write_error(payload: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))

        transport = SerialTransport(config, state, service)
        _install_link_cipher(config, state)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        mock_serial.write = MagicMock(side_effect=OSError("boom"))
        transport.serial = mock_serial

        ok = await transport.send_console(payload)
        assert not ok
        assert state.metrics.serial_failures == 1
    finally:
        state.cleanup()


@given(threshold=st.integers(1, 4))
async def test_feed_data_fallback_triggers_negotiation(threshold: int) -> None:
    config = _make_config()
    config.serial_baud = protocol.DEFAULT_BAUDRATE
    config.serial_safe_baud = 57600
    config.serial_fallback_threshold = threshold
    state = create_runtime_state(config)
    try:
        state.connection_fsm.connect()
        state.connection_fsm.synchronize()
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))

        transport = SerialTransport(config, state, service)
        _install_link_cipher(config, state)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True

        transport.serial = mock_serial
        bad_frame = b"\x7e\x01\x03" + b"x" * 20 + b"\x12\x34\x56\x78\x7e"

        with patch.object(transport, "invoke_rpc", AsyncMock(return_value=True)) as send_mock:
            for idx in range(threshold - 1):
                await transport.feed_data(bad_frame)
                assert transport.consecutive_crc_errors == idx + 1
                assert not send_mock.called

            await transport.feed_data(bad_frame)
            assert transport.consecutive_crc_errors == 0
            assert send_mock.called
    finally:
        state.cleanup()


async def test_serial_transport_toggle_dtr_error(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState, monkeypatch: Any
) -> None:
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    monkeypatch.setattr("time.sleep", MagicMock())
    transport = SerialTransport(runtime_config, runtime_state, None)
    mock_serial = MagicMock(spec=serial.Serial)
    type(mock_serial).dtr = PropertyMock(side_effect=OSError("I/O error"))
    transport.serial = mock_serial
    toggle_dtr_fn: Callable[[], Awaitable[None]] = transport.toggle_dtr
    await toggle_dtr_fn()
    assert transport.serial is mock_serial


@given(baud=st.integers(1, 10_000_000))
def test_serial_transport_switch_local_baudrate_error(baud: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        type(mock_serial).baudrate = PropertyMock(side_effect=ValueError("Invalid baud"))
        transport.serial = mock_serial
        switch_baud: Callable[[int], None] = transport.switch_local_baudrate
        with pytest.raises(RuntimeError):
            switch_baud(baud)
    finally:
        state.cleanup()


@given(
    tx_frames=st.integers(0, 10000),
    wcet_us=st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
)
async def test_read_mcu_pigweed_metrics_flattens_tree(tx_frames: int, wcet_us: float) -> None:
    """Read upstream MetricService data on a worker and flatten tokenized paths."""
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        def parse_metrics(_rpcs: object, _detokenizer: object, timeout_s: float) -> dict[str, object]:
            assert timeout_s == 0.25
            return {"bridge": {"tx_frames": tx_frames, "timing": {"wcet_us": wcet_us}}}

        with patch("mcubridge.transport.serial.metric_parser.parse_metrics", parse_metrics):
            assert await transport.read_mcu_pigweed_metrics(timeout_s=0.25) == {
                "bridge.tx_frames": tx_frames,
                "bridge.timing.wcet_us": wcet_us,
            }
    finally:
        state.cleanup()


@given(call_id=st.integers(1, 65535), payload=st.binary(min_size=1, max_size=64))
async def test_metric_service_stream_responses_route_to_upstream_pw_rpc_client(call_id: int, payload: bytes) -> None:
    """MetricService is not an application OperationSpec, but is a registered pw_rpc client."""
    config = _make_config()
    config.serial_shared_secret = b""
    config.allow_insecure_link = True
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial
        state.serial_tx_allowed.set()
        service_id = pw_ids.calculate("pw.metric.proto.MetricService")
        method_id = pw_ids.calculate("Get")
        request = RpcPacket(
            type=PacketType.REQUEST,
            channel_id=protocol.HDLC_ADDRESS_RPC,
            service_id=service_id,
            method_id=method_id,
            call_id=call_id,
        )
        transport.queue_rpc_packet(request.SerializeToString())

        response = RpcPacket(
            type=PacketType.SERVER_STREAM,
            channel_id=protocol.HDLC_ADDRESS_RPC,
            service_id=service_id,
            method_id=method_id,
            call_id=call_id,
            payload=payload,
        )
        with patch.object(transport.rpc_client, "process_packet", return_value=Status.OK) as process_packet:
            await transport.feed_data(ui_frame(protocol.HDLC_ADDRESS_RPC, response.SerializeToString()))
            process_packet.assert_called_once_with(response.SerializeToString())
    finally:
        state.cleanup()


@given(
    resource_id=st.integers(1, 0xFFFF),
    read_offset=st.integers(0, 1024),
    write_offset=st.integers(0, 1024),
    read_data=st.binary(min_size=1, max_size=64),
    write_data=st.binary(min_size=1, max_size=64),
)
async def test_pw_transfer_manager_reads_and_writes_with_offsets(
    resource_id: int,
    read_offset: int,
    write_offset: int,
    read_data: bytes,
    write_data: bytes,
) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        manager = MagicMock()
        manager.read.return_value = read_data
        manager.write.return_value = None
        with patch("mcubridge.transport.serial.PwTransferManager", return_value=manager) as manager_factory:
            transport = SerialTransport(config, state, None)
            mock_serial = MagicMock(spec=serial.Serial)
            mock_serial.is_open = True
            transport.serial = mock_serial

            data = await transport.transfer_read(resource_id, offset=read_offset)
            assert data == read_data
            manager.read.assert_called_once_with(resource_id, initial_offset=read_offset)

            await transport.transfer_write(resource_id, write_data, offset=write_offset)
            manager.write.assert_called_once_with(
                resource_id,
                write_data,
                initial_offset=write_offset,
            )
            manager_factory.assert_called_once()
            assert manager_factory.call_args.kwargs["max_chunk_size_bytes"] == 64
            assert manager_factory.call_args.args[0] is not None
            assert state.metrics.pw_transfer_reads == 1
            assert state.metrics.pw_transfer_writes == 1
            assert state.metrics.pw_transfer_bytes_read == len(read_data)
            assert state.metrics.pw_transfer_bytes_written == len(write_data)
            assert state.metrics.pw_transfer_failures == 0
            assert state.metrics.pw_transfer_duration_ms >= 0.0
    finally:
        state.cleanup()


@given(resource_id=st.integers(1, 0xFFFF))
async def test_pw_transfer_failure_is_counted_in_daemon_metrics(resource_id: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        manager = MagicMock()
        manager.read.side_effect = OSError("transfer link lost")
        with patch("mcubridge.transport.serial.PwTransferManager", return_value=manager):
            transport = SerialTransport(config, state, None)
            mock_serial = MagicMock(spec=serial.Serial)
            mock_serial.is_open = True
            transport.serial = mock_serial

            with pytest.raises(OSError, match="transfer link lost"):
                await transport.transfer_read(resource_id)

            assert state.metrics.pw_transfer_reads == 0
            assert state.metrics.pw_transfer_failures == 1
            assert state.metrics.pw_transfer_duration_ms >= 0.0
    finally:
        state.cleanup()


@given(resource_id=st.integers(1, 0xFFFF), payload=st.binary(min_size=1, max_size=32))
async def test_pw_transfer_rejects_disconnected_serial_link(resource_id: int, payload: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = False
        transport.serial = mock_serial

        with pytest.raises(ConnectionError, match="serial link is disconnected"):
            await transport.transfer_read(resource_id)
        with pytest.raises(ConnectionError, match="serial link is disconnected"):
            await transport.transfer_write(resource_id, payload)
    finally:
        state.cleanup()


@given(call_id=st.integers(1, 65535), payload=st.binary(min_size=1, max_size=64))
async def test_queue_rpc_packet_accepts_worker_thread(call_id: int, payload: bytes) -> None:
    """Pigweed pw_transfer invokes the RPC output callback from its worker thread."""
    config = _make_config()
    state = create_runtime_state(config)
    try:
        write_started = asyncio.Event()
        written_packets: list[bytes] = []

        async def fake_write(packet: bytes) -> bool:
            written_packets.append(packet)
            write_started.set()
            return True

        transport = SerialTransport(
            config,
            state,
            None,
            rpc_packet_writer=fake_write,
        )
        request = RpcPacket(
            type=PacketType.REQUEST,
            channel_id=protocol.HDLC_ADDRESS_RPC,
            service_id=0x1234,
            method_id=0x5678,
            call_id=call_id,
            payload=payload,
        )
        serialized = request.SerializeToString()

        await asyncio.to_thread(transport.queue_rpc_packet, serialized)
        await asyncio.wait_for(write_started.wait(), timeout=1.0)
        assert written_packets == [serialized]
    finally:
        state.cleanup()


@given(
    t1=st.integers(1, 1_000_000),
    t2=st.integers(1_000_001, 2_000_000),
    mcu_t=st.integers(1, 1_000_000),
)
async def test_unary_rpc_calls_use_pigweed_client_and_correlate_concurrently(t1: int, t2: int, mcu_t: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        outgoing: list[bytes] = []
        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, outgoing.append)],
            protocol.PW_SERVICES,
        )

        first_request = pb.ClockSyncRequest(host_time_us=t1)
        second_request = pb.ClockSyncRequest(host_time_us=t2)
        clock_sync_rpc = transport.rpcs.rpc.pb.ClockSyncService.ClockSync
        first = asyncio.create_task(transport.invoke_rpc(clock_sync_rpc, first_request))
        second = asyncio.create_task(transport.invoke_rpc(clock_sync_rpc, second_request))

        for _ in range(100):
            if len(outgoing) == 2:
                break
            await asyncio.sleep(0)
        assert len(outgoing) == 2

        requests = [pw_packets.decode(packet) for packet in outgoing]
        assert requests[0].call_id != requests[1].call_id
        assert all(request.type == PacketType.REQUEST for request in requests)

        for request in reversed(requests):
            host_time_us = t1 if request.payload == first_request.SerializeToString() else t2
            response = pb.ClockSyncResponse(host_time_us=host_time_us, mcu_time_us=mcu_t)
            packet = RpcPacket(
                type=PacketType.RESPONSE,
                channel_id=request.channel_id,
                service_id=request.service_id,
                method_id=request.method_id,
                call_id=request.call_id,
                payload=response.SerializeToString(),
                status=0,
            )
            assert transport.rpc_client.process_packet(packet.SerializeToString()).ok()

        first_result, second_result = await asyncio.gather(first, second)
        assert isinstance(first_result, pb.ClockSyncResponse)
        assert isinstance(second_result, pb.ClockSyncResponse)
        assert first_result.host_time_us == t1
        assert second_result.host_time_us == t2
    finally:
        state.cleanup()


@given(
    major=st.integers(0, 15),
    minor=st.integers(0, 30),
    patch_ver=st.integers(0, 99),
)
async def test_unary_rpc_decodes_empty_request_payload(major: int, minor: int, patch_ver: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        outgoing: list[bytes] = []
        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, outgoing.append)],
            protocol.PW_SERVICES,
        )

        send_task = asyncio.create_task(
            transport.invoke_rpc(transport.rpcs.rpc.pb.SystemService.GetVersion, pb.SubscribeRequest())
        )
        for _ in range(100):
            if outgoing:
                break
            await asyncio.sleep(0)
        assert len(outgoing) == 1

        request = pw_packets.decode(outgoing[0])
        assert request.type == PacketType.REQUEST
        assert request.payload == b""
        response = pb.VersionResponse(major=major, minor=minor, patch=patch_ver)
        packet = RpcPacket(
            type=PacketType.RESPONSE,
            channel_id=request.channel_id,
            service_id=request.service_id,
            method_id=request.method_id,
            call_id=request.call_id,
            payload=response.SerializeToString(),
            status=0,
        )
        assert transport.rpc_client.process_packet(packet.SerializeToString()).ok()
        assert await send_task == response
    finally:
        state.cleanup()


async def test_serial_transport_methods_with_none_serial(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    transport.serial = None

    switch_baud: Callable[[int], None] = transport.switch_local_baudrate
    switch_baud(115200)

    ok_call = MagicMock()
    failing_call = MagicMock(cancel=MagicMock(side_effect=RuntimeError("cancel failed")))
    cast(set[Any], transport.__dict__["_active_rpc_calls"]).update([ok_call, failing_call])
    await transport.reset()
    ok_call.cancel.assert_called_once()
    failing_call.cancel.assert_called_once()

    toggle_dtr: Callable[[], Awaitable[None]] = transport.toggle_dtr
    await toggle_dtr()

    await transport.stop()
    stop_event: asyncio.Event = transport.stop_event
    assert stop_event.is_set()

    runtime_config.serial_baud = runtime_config.serial_safe_baud
    transport.consecutive_crc_errors = runtime_config.serial_fallback_threshold - 1
    fallback_fn: Callable[[], Awaitable[None]] = transport.check_baudrate_fallback
    await fallback_fn()


@contextmanager
def _dispatch_session(
    mocker: MockerFixture, service: Any, config: RuntimeConfig
) -> Generator[tuple[SerialTransport, LinkCipher]]:
    """Yield a transport whose connect_and_run() uses a mocked port and a test-provided read loop."""
    state = create_runtime_state(config)
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    transport = SerialTransport(config, state, service, rpc_packet_writer=AsyncMock(return_value=True))
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.baudrate = config.serial_baud
    mocker.patch("serial.serial_for_url", return_value=mock_serial)
    mocker.patch.object(transport, "toggle_dtr", new=AsyncMock())
    try:
        yield transport, _install_link_cipher(config, state)
    finally:
        state.cleanup()


async def test_read_loop_keeps_reading_while_a_handler_is_blocked(mocker: MockerFixture) -> None:
    """Regression: a handler waiting for a later frame used to deadlock the serial link."""
    later_frame_read = asyncio.Event()
    all_handled = asyncio.Event()
    handled: list[bytes] = []

    async def handle(_key: Any, _call_id: int, payload: Any) -> None:
        await later_frame_read.wait()
        handled.append(payload.data)
        if len(handled) == 2:
            all_handled.set()

    service = AsyncMock()
    service.handle_mcu_frame = AsyncMock(side_effect=handle)
    with _dispatch_session(mocker, service, _make_config()) as (transport, mcu_cipher):

        async def read_loop(_ser: Any) -> None:
            for data in (b"first", b"second"):
                await transport.feed_data(
                    ui_frame(protocol.HDLC_ADDRESS_CONSOLE, mcu_cipher.encrypt(protocol.HDLC_ADDRESS_CONSOLE, data))
                )
            later_frame_read.set()
            await all_handled.wait()
            transport.stop_event.set()

        mocker.patch.object(transport, "read_loop", new=read_loop)
        async with asyncio.timeout(5):
            await transport.connect_and_run()
    assert handled == [b"first", b"second"]


async def test_dispatch_worker_reports_handler_failure_and_survives(mocker: MockerFixture) -> None:
    """A failing handler answers INTERNAL, a full queue RESOURCE_EXHAUSTED, and the link stays up."""
    mocker.patch("mcubridge.transport.serial.MCU_DISPATCH_QUEUE_LIMIT", 2)
    third_handled = asyncio.Event()

    async def handle(_key: Any, call_id: int, _payload: Any) -> None:
        if call_id == 1:
            raise ValueError("handler failure")
        third_handled.set()

    service = AsyncMock()
    service.handle_mcu_frame = AsyncMock(side_effect=handle)
    spec = protocol.BY_NAME["rpc.pb.MailboxService/Push"]
    assert spec.service_id is not None
    assert spec.method_id is not None
    service_id, method_id = spec.service_id, spec.method_id
    with _dispatch_session(mocker, service, _make_config()) as (transport, mcu_cipher):

        async def read_loop(_ser: Any) -> None:
            # feed_data never suspends here, so the worker cannot drain between frames.
            for call_id in (1, 2, 3):
                request = RpcPacket(
                    type=PacketType.REQUEST,
                    channel_id=protocol.HDLC_ADDRESS_RPC,
                    service_id=service_id,
                    method_id=method_id,
                    call_id=call_id,
                    payload=pb.MailboxPush(data=b"x").SerializeToString(),
                )
                await transport.feed_data(
                    ui_frame(
                        protocol.HDLC_ADDRESS_RPC,
                        mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, request.SerializeToString()),
                    )
                )
            await third_handled.wait()
            await asyncio.sleep(0.01)
            transport.stop_event.set()

        mocker.patch.object(transport, "read_loop", new=read_loop)
        async with asyncio.timeout(5):
            await transport.connect_and_run()
        writer = cast(AsyncMock, _private_attribute(transport, "_rpc_packet_writer"))
        replies = [pw_packets.decode(call.args[0]) for call in writer.await_args_list]
    assert [(reply.type, reply.call_id, reply.status) for reply in replies] == [
        (PacketType.SERVER_ERROR, 3, Status.RESOURCE_EXHAUSTED.value),
        (PacketType.SERVER_ERROR, 1, Status.INTERNAL.value),
    ]


async def test_baudrate_fallback_runs_outside_the_read_loop_and_reconnects_on_failure(mocker: MockerFixture) -> None:
    """Regression: the fallback awaited a reply that only its own read loop could deliver."""
    config = _make_config()
    config.serial_baud = 230400
    config.serial_safe_baud = 115200
    config.serial_fallback_threshold = 1
    still_reading = asyncio.Event()

    with _dispatch_session(mocker, AsyncMock(), config) as (transport, _):

        async def negotiate(target_baud: int) -> bool:
            if target_baud == config.serial_baud:
                return True
            await still_reading.wait()
            return False

        async def read_loop(_ser: Any) -> None:
            await transport.feed_data(b"\x7e\x01\x03" + b"x" * 20 + b"\x12\x34\x56\x78\x7e")
            still_reading.set()
            await asyncio.Event().wait()

        mocker.patch.object(transport, "negotiate_baudrate", new=negotiate)
        mocker.patch.object(transport, "read_loop", new=read_loop)
        async with asyncio.timeout(5):
            with pytest.raises(ConnectionError, match="Unable to fall back"):
                await transport.connect_and_run()


async def test_queued_baudrate_fallback_is_skipped_once_the_link_is_at_the_safe_rate(mocker: MockerFixture) -> None:
    config = _make_config()
    with _dispatch_session(mocker, AsyncMock(), config) as (transport, _):
        transport.serial = MagicMock(spec=serial.Serial, baudrate=config.serial_safe_baud)
        negotiate = mocker.patch.object(transport, "negotiate_baudrate", AsyncMock())
        await _private_attribute(transport, "_fall_back_to_safe_baudrate")()
        negotiate.assert_not_awaited()


async def test_full_dispatch_queue_drops_frames_without_a_pending_call(mocker: MockerFixture) -> None:
    """Console data has no RPC to reject: the excess is dropped without blocking or answering."""
    mocker.patch("mcubridge.transport.serial.MCU_DISPATCH_QUEUE_LIMIT", 2)
    handled: list[bytes] = []
    queue_drained = asyncio.Event()

    async def handle(_key: Any, _call_id: int, payload: Any) -> None:
        handled.append(payload.data)
        if len(handled) == 2:
            queue_drained.set()

    service = AsyncMock()
    service.handle_mcu_frame = AsyncMock(side_effect=handle)
    with _dispatch_session(mocker, service, _make_config()) as (transport, mcu_cipher):

        async def read_loop(_ser: Any) -> None:
            # feed_data never suspends here, so the worker cannot drain between frames.
            for data in (b"first", b"second", b"overflow"):
                await transport.feed_data(
                    ui_frame(protocol.HDLC_ADDRESS_CONSOLE, mcu_cipher.encrypt(protocol.HDLC_ADDRESS_CONSOLE, data))
                )
            await queue_drained.wait()
            await asyncio.sleep(0.01)
            transport.stop_event.set()

        mocker.patch.object(transport, "read_loop", new=read_loop)
        async with asyncio.timeout(5):
            await transport.connect_and_run()
        cast(AsyncMock, _private_attribute(transport, "_rpc_packet_writer")).assert_not_awaited()
    assert handled == [b"first", b"second"]


async def test_serial_read_loop_branches(runtime_config: RuntimeConfig, runtime_state: RuntimeState) -> None:
    transport = SerialTransport(runtime_config, runtime_state, AsyncMock())
    _install_link_cipher(runtime_config, runtime_state)
    mock_serial = MagicMock(spec=serial.Serial)

    stop_event: asyncio.Event = transport.stop_event
    stop_event.set()
    read_loop: Callable[..., Awaitable[None]] = transport.read_loop
    await read_loop(mock_serial)
    mock_serial.read_until.assert_not_called()

    # Test OSError during active read loop
    stop_event.clear()
    mock_serial.read_until.side_effect = OSError(5, "Input/output error")
    await read_loop(mock_serial)

    # Test OSError when stopped concurrently during shutdown
    def _readuntil_during_stop(*_args: Any, **_kwargs: Any) -> Any:
        stop_event.set()
        raise OSError(5, "device disconnected")

    stop_event.clear()
    mock_serial.read_until.side_effect = _readuntil_during_stop
    await read_loop(mock_serial)
    assert stop_event.is_set()

    assert transport.consecutive_crc_errors == 0


async def test_serial_transport_connect_exceptions(runtime_config: RuntimeConfig, runtime_state: RuntimeState) -> None:
    async def _cancel_run() -> None:
        raise asyncio.CancelledError()

    transport_cancel = SerialTransport(runtime_config, runtime_state, AsyncMock())
    transport_cancel.connect_and_run = _cancel_run
    await transport_cancel.run()

    async def _fatal_run() -> None:
        raise SerialHandshakeFatal("Fatal")

    transport_fatal = SerialTransport(runtime_config, runtime_state, AsyncMock())
    transport_fatal.connect_and_run = _fatal_run
    with pytest.raises(SerialHandshakeFatal):
        await transport_fatal.run()


async def test_serial_transport_edge_branches(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, AsyncMock())
    _install_link_cipher(runtime_config, runtime_state)

    # 1. invoke_rpc() and send_console() when serial is None
    transport.serial = None
    res = await transport.invoke_rpc(transport.rpcs.rpc.pb.GpioService.DigitalWrite, pb.DigitalWrite(pin=1, value=1))
    assert res is False
    assert await transport.send_console(b"offline") is False

    # 3. send_rpc_message when serial_tx_allowed is clear and wait times out
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=10)
    mock_serial.flush = MagicMock()
    transport.serial = mock_serial
    runtime_state.serial_tx_allowed.clear()
    mocker.patch("mcubridge.transport.serial.FLOW_CONTROL_WAIT_TIMEOUT_SECONDS", 0.01)
    res_raw = await transport.send_rpc_message("rpc.pb.GpioService/DigitalWrite", pb.DigitalWrite(pin=7, value=1))
    assert res_raw is True
    runtime_state.serial_tx_allowed.set()

    # 4. negotiate_baudrate when send fails, raises, or succeeds
    negotiate: Callable[[int], Awaitable[bool]] = transport.negotiate_baudrate
    mocker.patch.object(transport, "invoke_rpc", AsyncMock(return_value=False))
    res_neg_fail = await negotiate(115200)
    assert res_neg_fail is False

    mocker.patch.object(transport, "invoke_rpc", AsyncMock(side_effect=OSError("Write failed")))
    assert await negotiate(115200) is False

    mocker.patch.object(transport, "invoke_rpc", AsyncMock(return_value=True))
    res_neg_ok = await negotiate(115200)
    assert res_neg_ok is True


async def test_serial_reader_task_reconnects(mocker: MockerFixture) -> None:
    """Test that reader task re-establishes connection on failure."""
    config = RuntimeConfig(
        serial_port="/dev/test0",
        serial_baud=protocol.DEFAULT_BAUDRATE,
        serial_safe_baud=protocol.DEFAULT_SAFE_BAUDRATE,
        cloud_host="localhost",
        cloud_port=1883,
        cloud_tls=False,
        cloud_cafile=None,
        cloud_certfile=None,
        cloud_keyfile=None,
        topic_prefix="br",
        allowed_commands=(),
        file_system_root=".tmp_tests/reconnect_fs",
        process_timeout=5,
        reconnect_delay=1,
        serial_shared_secret=b"s_e_c_r_e_t_mock",
        allow_non_tmp_paths=True,
    )
    state = AsyncMock(spec=RuntimeState)
    service = AsyncMock(spec=BridgeService)
    service.on_serial_connected = AsyncMock()
    service.on_serial_disconnected = AsyncMock()
    service.register_serial_sender = MagicMock()

    import serial
    from serial import SerialException

    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.read_until.side_effect = SerialException("Connection lost")
    mock_serial.dtr = True
    mock_serial.baudrate = 115200

    mock_serial_for_url = MagicMock(return_value=mock_serial)
    sleep_count = 0

    async def mock_sleep_fn(_duration: Any) -> None:
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 10:
            raise RuntimeError("Break Loop")

    mock_sleep = AsyncMock(side_effect=mock_sleep_fn)

    mocker.patch("serial.serial_for_url", mock_serial_for_url)
    mocker.patch("asyncio.sleep", mock_sleep)
    mocker.patch("time.sleep", MagicMock())
    transport = SerialTransport(config, state, service)
    with pytest.raises(RuntimeError, match="Break Loop"):
        await transport.run()

    assert mock_serial_for_url.call_count >= 2
    assert service.on_serial_connected.called
    assert service.on_serial_disconnected.called


@given(raw_bytes=st.binary(min_size=0, max_size=256))
async def test_feed_data_fuzz_resilience_property(raw_bytes: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        transport = SerialTransport(config, state, service)

        # Fuzz feed_data with arbitrary bytes: must never raise unhandled exceptions
        await transport.feed_data(raw_bytes)
        assert state.serial_decode_errors >= 0
    finally:
        state.cleanup()


@given(
    seq_id=st.integers(1, protocol.UINT16_MAX),
    pin=st.integers(0, 0xFFFF),
    value=st.integers(0, 1),
)
async def test_send_rpc_message_typed_request_and_sequence_property(
    seq_id: int,
    pin: int,
    value: int,
) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))

        transport = SerialTransport(config, state, service)
        _install_link_cipher(config, state)

        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        mock_serial.write = MagicMock(return_value=10)
        mock_serial.flush = MagicMock()
        transport.serial = mock_serial

        ok = await transport.send_rpc_message(
            "rpc.pb.GpioService/DigitalWrite", pb.DigitalWrite(pin=pin, value=value), call_id=seq_id
        )
        assert ok is True
        assert mock_serial.write.called
        written_data: bytes = mock_serial.write.call_args[0][0]
        # HDLC frame starts and ends with FRAME_DELIMITER (0x7E)
        assert written_data.startswith(protocol.FRAME_DELIMITER)
        assert written_data.endswith(protocol.FRAME_DELIMITER)
        # HDLC decoding must succeed
        decoder = FrameDecoder()
        frames = list(decoder.process(written_data))
        assert len(frames) == 1
        assert frames[0].ok()
    finally:
        state.cleanup()


async def test_connect_and_run_synchronizes_before_baudrate_negotiation(mocker: MockerFixture) -> None:
    config = _make_config()
    config.serial_baud = 230400
    config.serial_safe_baud = 115200
    state = create_runtime_state(config)
    service = AsyncMock()
    transport = SerialTransport(config, state, service)
    mock_serial = MagicMock(spec=serial.Serial)
    order: list[str] = []

    async def on_connected() -> None:
        order.append("synchronized")
        state.connection_fsm.connect()
        state.connection_fsm.synchronize()
        state.link_cipher = LinkCipher.for_host(
            config.serial_shared_secret,
            bytes(range(protocol.HANDSHAKE_NONCE_LENGTH)),
            bytes(range(16, 32)),
        )
        transport.stop_event.set()

    async def negotiate(target_baud: int) -> bool:
        assert target_baud == config.serial_baud
        assert state.is_synchronized
        assert state.link_cipher is not None
        order.append("baudrate")
        return True

    service.on_serial_connected.side_effect = on_connected
    transport.negotiate_baudrate = AsyncMock(side_effect=negotiate)
    transport.read_loop = AsyncMock()
    mocker.patch("serial.serial_for_url", return_value=mock_serial)
    mocker.patch.object(transport, "toggle_dtr", new=AsyncMock())

    try:
        await transport.connect_and_run()
        assert order == ["synchronized", "baudrate"]
    finally:
        state.cleanup()


def _expected_log_detokenize_failures(transport: SerialTransport, payload: bytes) -> int:
    if transport.detokenizer.detokenize(payload).ok():
        return 0
    try:
        stripped = payload.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        return 1
    return 0 if stripped and all(ch.isprintable() or ch in "\r\n\t" for ch in stripped) else 1


@given(payload=st.binary(min_size=1, max_size=64))
async def test_serial_transport_process_hdlc_log_frame(payload: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        peer_cipher = _install_link_cipher(config, state)
        mock_frame = MagicMock()
        mock_frame.address = protocol.HDLC_ADDRESS_LOG
        mock_frame.data = peer_cipher.encrypt(protocol.HDLC_ADDRESS_LOG, payload)
        mock_frame.raw_encoded = b"~test~"
        expected_failures = _expected_log_detokenize_failures(transport, payload)
        await transport.process_hdlc_frame(mock_frame)
        assert state.metrics.serial_frames_received == 1
        assert state.metrics.pw_log_frames_received == 1
        assert state.metrics.pw_log_detokenize_failures == expected_failures
    finally:
        state.cleanup()


# ---------------------------------------------------------------------------
# Pigweed RPC response mapping and dispatch (regressions for PR #58)
# ---------------------------------------------------------------------------

_PKT_REQUEST = int(PacketType.REQUEST)
_PKT_RESPONSE = int(PacketType.RESPONSE)
_PKT_SERVER_ERROR = int(PacketType.SERVER_ERROR)


def _rpc_frame(
    command: str,
    *,
    packet_type: int,
    call_id: int,
    payload: bytes | Any = b"",
    status: Status = Status.OK,
    cipher: LinkCipher | None = None,
) -> bytes:
    spec = protocol.get_operation(command)
    assert spec is not None
    assert spec.service_id is not None
    assert spec.method_id is not None
    packet = encode_rpc_packet(
        (spec.service_id, spec.method_id),
        payload,
        call_id=call_id,
        channel_id=1,
        packet_type=packet_type,
        status=status,
    )
    if cipher is not None:
        packet = cipher.encrypt(protocol.HDLC_ADDRESS_RPC, packet)
    return ui_frame(protocol.HDLC_ADDRESS_RPC, packet)


def _service_with_mocked_dispatch(config: RuntimeConfig, state: RuntimeState) -> tuple[BridgeService, AsyncMock]:
    service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
    handle_mock = AsyncMock()
    service.handle_mcu_frame = handle_mock
    return service, handle_mock


@given(
    call_id=st.integers(1, 65535),
    nonce=st.binary(min_size=16, max_size=16),
    tag=st.binary(min_size=16, max_size=16),
)
async def test_link_sync_response_maps_to_resp_id_and_dispatches(call_id: int, nonce: bytes, tag: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        reply = pb.LinkSync(nonce=nonce, tag=tag)
        sync_spec = protocol.get_operation("rpc.pb.SystemService/LinkSync")
        assert sync_spec is not None

        await transport.feed_data(
            _rpc_frame("rpc.pb.SystemService/LinkSync", packet_type=_PKT_RESPONSE, call_id=call_id, payload=reply)
        )

        handle_mock.assert_awaited_once()
        assert handle_mock.await_args is not None
        cmd_id, seq_id, payload = handle_mock.await_args.args
        assert cmd_id == (sync_spec.service_id, sync_spec.method_id)
        assert seq_id == call_id
        assert isinstance(payload, pb.LinkSync)
        assert payload.nonce == reply.nonce
    finally:
        state.cleanup()


@given(call_id=st.integers(1, 65535))
async def test_unhandled_response_is_not_redispatched(call_id: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        mcu_cipher = _install_link_cipher(config, state)

        await transport.feed_data(
            _rpc_frame("rpc.pb.GpioService/DigitalWrite", packet_type=_PKT_RESPONSE, call_id=call_id, cipher=mcu_cipher)
        )

        handle_mock.assert_not_awaited()
    finally:
        state.cleanup()


@given(
    packet_type=st.sampled_from([_PKT_RESPONSE, _PKT_SERVER_ERROR]),
    status=st.sampled_from([Status.INTERNAL, Status.INVALID_ARGUMENT, Status.UNAVAILABLE, Status.NOT_FOUND]),
    call_id=st.integers(min_value=1, max_value=1000),
)
async def test_error_rpc_packets_map_to_status_error(
    packet_type: int,
    status: Status,
    call_id: int,
) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        mcu_cipher = _install_link_cipher(config, state)

        method = "rpc.pb.SystemService/GetVersion" if packet_type == _PKT_RESPONSE else "rpc.pb.GpioService/DigitalRead"
        payload = pb.VersionResponse(major=1) if packet_type == _PKT_RESPONSE else None
        await transport.feed_data(
            _rpc_frame(
                method,
                packet_type=packet_type,
                call_id=call_id,
                payload=payload,
                status=status,
                cipher=mcu_cipher,
            )
        )

        handle_mock.assert_awaited_once()
        assert handle_mock.await_args is not None
        expected_status = status.value if status != Status.OK else Status.INTERNAL.value
        assert handle_mock.await_args.args[:2] == (expected_status, call_id)
    finally:
        state.cleanup()


@given(call_id=st.integers(1, 65535))
async def test_mcu_request_is_dispatched_by_pigweed_service_and_method(call_id: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        mcu_cipher = _install_link_cipher(config, state)

        await transport.feed_data(
            _rpc_frame(
                "rpc.pb.DataStoreService/Get",
                packet_type=_PKT_REQUEST,
                call_id=call_id,
                cipher=mcu_cipher,
            )
        )

        handle_mock.assert_awaited_once()
        assert handle_mock.await_args is not None
        spec = protocol.get_operation("rpc.pb.DataStoreService/Get")
        assert spec is not None
        assert spec.service_id is not None
        assert spec.method_id is not None
        assert handle_mock.await_args.args[:2] == ((spec.service_id, spec.method_id), call_id)
    finally:
        state.cleanup()


@given(call_id=st.integers(1, 65535))
async def test_unparseable_response_payload_is_forwarded_as_bytes(call_id: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        garbage = b"\x0a\xff"  # length-delimited field claiming 255 bytes: truncated
        sync_spec = protocol.get_operation("rpc.pb.SystemService/LinkSync")
        assert sync_spec is not None

        await transport.feed_data(
            _rpc_frame("rpc.pb.SystemService/LinkSync", packet_type=_PKT_RESPONSE, call_id=call_id, payload=garbage)
        )

        handle_mock.assert_awaited_once()
        assert handle_mock.await_args is not None
        cmd_id, _seq, payload = handle_mock.await_args.args
        assert cmd_id == (sync_spec.service_id, sync_spec.method_id)
        assert payload == garbage
    finally:
        state.cleanup()


async def test_malformed_rpc_packet_counts_decode_error() -> None:
    from pw_hdlc.encode import ui_frame

    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        mcu_cipher = _install_link_cipher(config, state)

        await transport.feed_data(
            ui_frame(
                protocol.HDLC_ADDRESS_RPC,
                mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, b"\x0a\xff"),
            )
        )

        assert state.serial_decode_errors == 1
        handle_mock.assert_not_awaited()
    finally:
        state.cleanup()


@given(
    unknown_addr=st.integers(0x10, 0x7F).filter(
        lambda a: a not in (protocol.HDLC_ADDRESS_RPC, protocol.HDLC_ADDRESS_LOG, protocol.HDLC_ADDRESS_CONSOLE)
    )
)
async def test_frames_without_service_or_unknown_address_are_consumed(unknown_addr: int) -> None:
    from pw_hdlc.encode import ui_frame

    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mcu_cipher = _install_link_cipher(config, state)
        before = state.metrics.serial_frames_received

        await transport.feed_data(
            ui_frame(
                protocol.HDLC_ADDRESS_CONSOLE,
                mcu_cipher.encrypt(protocol.HDLC_ADDRESS_CONSOLE, b"hi"),
            )
        )
        await transport.feed_data(
            _rpc_frame("rpc.pb.DataStoreService/Get", packet_type=_PKT_REQUEST, call_id=1, cipher=mcu_cipher)
        )
        await transport.feed_data(ui_frame(unknown_addr, mcu_cipher.encrypt(unknown_addr, b"ignored")))

        assert state.metrics.serial_frames_received == before + 3
        assert state.serial_decode_errors == 0
    finally:
        state.cleanup()


@given(payload=st.binary(max_size=256))
async def test_send_console_payload_variants(payload: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mcu_cipher = _install_link_cipher(config, state)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        assert await transport.send_console(payload)

        written = next(iter(FrameDecoder().process(mock_serial.write.call_args_list[0].args[0])))
        assert written.address == protocol.HDLC_ADDRESS_CONSOLE
        assert mcu_cipher.decrypt(written.address, written.data) == payload
    finally:
        state.cleanup()


@given(data=st.binary(min_size=1, max_size=64))
async def test_bidirectional_ack_response_returns_true_and_is_not_redispatched(data: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service, handle_mock = _service_with_mocked_dispatch(config, state)
        transport = SerialTransport(config, state, service)
        mcu_cipher = _install_link_cipher(config, state)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        outgoing: list[bytes] = []

        def queue_rpc_packet(packet: bytes) -> None:
            outgoing.append(packet)
            transport.queue_rpc_packet(packet)

        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, queue_rpc_packet)],
            protocol.PW_SERVICES,
        )
        send_task = asyncio.create_task(
            transport.invoke_rpc(transport.rpcs.rpc.pb.MailboxService.Push, pb.MailboxPush(data=data))
        )
        for _ in range(100):
            if outgoing:
                break
            await asyncio.sleep(0)
        assert len(outgoing) == 1

        request = pw_packets.decode(outgoing[0])
        assert request.type == PacketType.REQUEST
        response = RpcPacket(
            type=PacketType.RESPONSE,
            channel_id=request.channel_id,
            service_id=request.service_id,
            method_id=request.method_id,
            call_id=request.call_id,
            payload=b"",
            status=0,
        )
        response_frame = ui_frame(
            protocol.HDLC_ADDRESS_RPC,
            mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, response.SerializeToString()),
        )
        await transport.feed_data(response_frame)

        assert await send_task == pb.Empty()
        handle_mock.assert_not_awaited()
        for _ in range(100):
            if not transport.__dict__["_rpc_write_tasks"]:
                break
            await asyncio.sleep(0.01)
    finally:
        state.cleanup()


def _make_rpc_packet(packet_type: int, call_id: int = 41) -> bytes:
    spec = protocol.get_operation("rpc.pb.ClockSyncService/ClockSync")
    assert spec is not None
    assert spec.service_id is not None
    assert spec.method_id is not None
    return RpcPacket(
        type=cast(Any, packet_type),
        channel_id=protocol.HDLC_ADDRESS_RPC,
        service_id=spec.service_id,
        method_id=spec.method_id,
        call_id=call_id,
    ).SerializeToString()


@given(
    req_call_id=st.integers(1, 30000),
    resp_call_id=st.integers(30001, 65535),
)
async def test_queue_rpc_packet_tracks_client_routing_direction_only(req_call_id: int, resp_call_id: int) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        written: list[bytes] = []

        async def capture(packet: bytes) -> bool:
            written.append(packet)
            return True

        transport = SerialTransport(config, state, None, rpc_packet_writer=capture)
        request = _make_rpc_packet(PacketType.REQUEST, call_id=req_call_id)
        client_error = _make_rpc_packet(PacketType.CLIENT_ERROR, call_id=req_call_id)
        response = _make_rpc_packet(PacketType.RESPONSE, call_id=resp_call_id)
        packets = [request, client_error, response]

        transport.queue_rpc_packet(request)
        request_key = (lambda p: (p.channel_id, p.service_id, p.method_id, p.call_id))(pw_packets.decode(request))
        assert request_key in transport.__dict__["_active_client_route_keys"]
        transport.queue_rpc_packet(client_error)
        assert request_key not in cast(set[tuple[int, int, int, int]], transport.__dict__["_active_client_route_keys"])
        transport.queue_rpc_packet(response)

        for _ in range(100):
            if len(written) == len(packets) and not transport.__dict__["_rpc_write_tasks"]:
                break
            await asyncio.sleep(0.01)

        assert written == packets
        assert not cast(set[tuple[int, int, int, int]], transport.__dict__["_active_client_route_keys"])
    finally:
        state.cleanup()


def test_queue_rpc_packet_rejects_calls_outside_event_loop(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    packet = _make_rpc_packet(int(PacketType.REQUEST))

    with pytest.raises(RuntimeError, match="outside the asyncio event loop"):
        transport.queue_rpc_packet(packet)

    assert not cast(set[tuple[int, int, int, int]], transport.__dict__["_active_client_route_keys"])

    adopted_written: list[bytes] = []

    async def _capture_adopted(raw: bytes) -> bool:
        adopted_written.append(raw)
        return True

    sync_constructed = SerialTransport(runtime_config, runtime_state, None, rpc_packet_writer=_capture_adopted)

    async def _drive_adopted() -> None:
        sync_constructed.queue_rpc_packet(packet)
        for _ in range(100):
            if adopted_written and not sync_constructed.__dict__["_rpc_write_tasks"]:
                break
            await asyncio.sleep(0.01)

    asyncio.run(_drive_adopted())
    assert adopted_written == [packet]


async def test_rpc_write_refuses_unauthenticated_link_after_flow_control_timeout(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState, monkeypatch: Any
) -> None:
    import mcubridge.transport.serial as serial_mod

    monkeypatch.setattr(serial_mod, "FLOW_CONTROL_WAIT_TIMEOUT_SECONDS", 0.0)
    transport = SerialTransport(runtime_config, runtime_state, None)
    transport.serial = None
    transport.queue_rpc_packet(_make_rpc_packet(int(PacketType.REQUEST)))
    for _ in range(100):
        if not transport.__dict__["_rpc_write_tasks"]:
            break
        await asyncio.sleep(0.01)

    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    transport.serial = mock_serial
    runtime_state.serial_tx_allowed.clear()
    runtime_state.mcu_is_paused = True

    transport.queue_rpc_packet(_make_rpc_packet(int(PacketType.REQUEST)))
    for _ in range(100):
        if not transport.__dict__["_rpc_write_tasks"]:
            break
        await asyncio.sleep(0.01)

    assert runtime_state.serial_tx_allowed.is_set()
    assert runtime_state.mcu_is_paused is False
    mock_serial.write.assert_not_called()

    runtime_config.serial_shared_secret = b""
    mock_serial.write = MagicMock(side_effect=OSError("serial write failed"))
    transport.queue_rpc_packet(_make_rpc_packet(int(PacketType.REQUEST)))
    for _ in range(100):
        if not transport.__dict__["_rpc_write_tasks"]:
            break
        await asyncio.sleep(0.01)
    mock_serial.write.assert_called_once()


def _private_attribute(instance: object, name: str) -> Any:
    return getattr(instance, name)


@given(pin=st.integers(0, 63), enabled=st.booleans())
async def test_invoke_rpc_dispatches_server_streaming_directly(pin: int, enabled: bool) -> None:
    config = _make_config()
    config.serial_shared_secret = b""
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        mock_serial.write = MagicMock(return_value=16)
        mock_serial.flush = MagicMock()
        transport.serial = mock_serial

        ok = await transport.invoke_rpc(
            transport.rpcs.rpc.pb.GpioService.SubscribePins,
            pb.PinSubscribeRequest(pin=pin, enabled=enabled),
        )
        assert ok is True
        transport.cancel_pin_stream()
    finally:
        state.cleanup()


async def test_invoke_rpc_completion_without_response_and_error_callback(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState, monkeypatch: Any
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    rpc_method = MagicMock()
    call = MagicMock()
    call.response = None

    def complete_without_payload(_request: Any, *, on_completed: Any, on_error: Any) -> Any:
        _ = on_error
        on_completed(call, MagicMock(ok=MagicMock(return_value=True)))
        on_completed(call, MagicMock(ok=MagicMock(return_value=True)))
        return call

    rpc_method.invoke.side_effect = complete_without_payload
    invoke_rpc_with_retries = cast(
        Callable[[Any, Any, str, float], Coroutine[Any, Any, Any]],
        _private_attribute(transport, "_invoke_rpc_with_retries"),
    )
    active_rpc_calls = _private_attribute(transport, "_active_rpc_calls")
    result = await invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 1.0)
    assert result is True
    assert call not in active_rpc_calls

    expected_resp = pb.ClockSyncResponse(host_time_us=1, mcu_time_us=2)
    call.response = expected_resp
    response_result = await invoke_rpc_with_retries(
        rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 1.0
    )
    assert response_result == expected_resp
    call.response = None

    def fail_callback(_request: Any, *, on_completed: Any, on_error: Any) -> Any:
        _ = on_completed
        active_rpc_calls.clear()
        on_error(call, RuntimeError("remote failure"))
        on_error(call, RuntimeError("duplicate failure"))
        return call

    rpc_method.invoke.side_effect = fail_callback
    result = await invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 1.0)
    assert not result
    assert call not in active_rpc_calls

    def complete_with_non_ok_status(_request: Any, *, on_completed: Any, on_error: Any) -> Any:
        _ = on_error
        on_completed(call, MagicMock(ok=MagicMock(return_value=False)))
        return call

    rpc_method.invoke.side_effect = complete_with_non_ok_status
    result = await invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 1.0)
    assert not result
    assert call not in active_rpc_calls

    rpc_method.invoke.side_effect = RuntimeError("invoke error")
    result = await invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 1.0)
    assert not result

    transport.max_attempts = 2
    call.cancel.side_effect = [RuntimeError("cancel race"), None]
    rpc_method.invoke.side_effect = None
    rpc_method.invoke.return_value = call
    monkeypatch.setattr("mcubridge.transport.serial.SERIAL_HANDSHAKE_BACKOFF_BASE", 0.0)
    result = await invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 0.001)
    assert not result
    assert call.cancel.call_count == 2

    call.cancel.reset_mock()
    call.cancel.side_effect = ValueError("cancel on task abort")
    cancel_task = asyncio.create_task(
        invoke_rpc_with_retries(rpc_method, pb.ClockSyncRequest(host_time_us=1), "ClockSync/Sync", 10.0)
    )
    for _ in range(100):
        if active_rpc_calls:
            break
        await asyncio.sleep(0)
    active_rpc_calls.clear()
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    call.cancel.assert_called_once()


@pytest.mark.parametrize(
    ("operation", "request_message", "expected_attempts"),
    [
        ("rpc.pb.SpiService/Transfer", pb.SpiTransfer(data=b"\x01"), 1),
        ("rpc.pb.SystemService/GetVersion", pb.SubscribeRequest(), 3),
    ],
)
async def test_lost_reply_is_retried_only_for_repeatable_operations(
    operation: str, request_message: Any, expected_attempts: int, mocker: MockerFixture
) -> None:
    """Regression: a lost reply repeated SPI transactions on external hardware."""
    mocker.patch("mcubridge.transport.serial.SERIAL_HANDSHAKE_BACKOFF_BASE", 0.0)
    config = _make_config()
    state = create_runtime_state(config)
    sent: list[bytes] = []

    async def silent_mcu(packet: bytes) -> bool:
        sent.append(packet)
        return True

    try:
        transport = SerialTransport(config, state, None, rpc_packet_writer=silent_mcu)
        transport.max_attempts = 3
        transport.serial = MagicMock(spec=serial.Serial, is_open=True)
        method = transport.rpc_channel.method(operation)
        assert await transport.invoke_rpc(method, request_message, timeout=0.01) is False
        await asyncio.sleep(0)
        requests = [pkt for pkt in map(pw_packets.decode, sent) if pkt.type == PacketType.REQUEST]
        assert len(requests) == expected_attempts
    finally:
        state.cleanup()


async def test_pigweed_gpio_server_stream_lifecycle_backpressure_and_rejection() -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        service = BridgeService(config, state, AsyncMock(spec=SerialTransport))
        transport = SerialTransport(config, state, service)
        service.serial = transport
        mcu_cipher = _install_link_cipher(config, state)
        state.connection_fsm.connect()
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        mock_serial.write = MagicMock(return_value=16)
        mock_serial.flush = MagicMock()
        transport.serial = mock_serial

        outgoing: list[bytes] = []

        def capture_rpc_packet(packet: bytes) -> None:
            outgoing.append(packet)
            transport.queue_rpc_packet(packet)

        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, capture_rpc_packet)],
            protocol.PW_SERVICES,
        )
        service.cloud_publisher = AsyncMock()

        # 1. Open server-streaming subscription via GpioService.subscribe_pin
        sub_res = await service.gpio.subscribe_pin(13, mode="INPUT_PULLUP", interval_ms=50, hysteresis=1)
        assert sub_res["status"] == "ok"
        req_pkt = pw_packets.decode(outgoing[-1])

        # 2. Emit 66 PinUpdateEvent messages to exercise bounded queue + backpressure drop
        stream_queue = cast(deque[Any], _private_attribute(transport, "_stream_event_queue"))
        enqueue_fn = cast(Callable[[Any], None], _private_attribute(transport, "_enqueue_stream_event"))
        for idx in range(66):
            enqueue_fn(pb.PinUpdateEvent(pin=13, value=idx, timestamp_micros=1000 + idx))
        assert len(stream_queue) == 64
        assert _private_attribute(transport, "_stream_backpressure_drops") == 2

        drain_fn = cast(Callable[[], Coroutine[Any, Any, None]], _private_attribute(transport, "_drain_stream_events"))
        await drain_fn()
        assert not stream_queue
        assert state.pin_events_count == 64

        # 3. Feed a live encrypted PacketType.SERVER_STREAM frame over HDLC
        evt_payload = pb.PinUpdateEvent(pin=13, value=1, timestamp_micros=777777).SerializeToString()
        stream_pkt = RpcPacket(
            type=PacketType.SERVER_STREAM,
            channel_id=req_pkt.channel_id,
            service_id=req_pkt.service_id,
            method_id=req_pkt.method_id,
            call_id=req_pkt.call_id,
            payload=evt_payload,
        )
        await transport.feed_data(
            ui_frame(
                protocol.HDLC_ADDRESS_RPC,
                mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, stream_pkt.SerializeToString()),
            )
        )
        assert state.pin_events_count == 65

        # 4. Feed PacketType.RESPONSE (status=OK) when MCU closes the stream cleanly
        close_pkt = RpcPacket(
            type=PacketType.RESPONSE,
            channel_id=req_pkt.channel_id,
            service_id=req_pkt.service_id,
            method_id=req_pkt.method_id,
            call_id=req_pkt.call_id,
            status=0,
        )
        await transport.feed_data(
            ui_frame(
                protocol.HDLC_ADDRESS_RPC,
                mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, close_pkt.SerializeToString()),
            )
        )
        assert not _private_attribute(transport, "_active_stream_calls")

        # 5. Reconnect and resubscribe active pin, then cancel stream explicitly
        assert await service.gpio.resubscribe_pins() == 1
        assert transport.cancel_pin_stream()
        assert not transport.cancel_pin_stream()

        # 6. Immediate MCU rejection (RESOURCE_EXHAUSTED = 8) fails subscribe_pin
        def reject_immediately(packet: bytes) -> None:
            outgoing.append(packet)
            transport.queue_rpc_packet(packet)
            pkt = pw_packets.decode(packet)
            if pkt.type == PacketType.REQUEST:
                rej = RpcPacket(
                    type=PacketType.RESPONSE,
                    channel_id=pkt.channel_id,
                    service_id=pkt.service_id,
                    method_id=pkt.method_id,
                    call_id=pkt.call_id,
                    status=8,
                ).SerializeToString()
                rej_frame = ui_frame(
                    protocol.HDLC_ADDRESS_RPC,
                    mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, rej),
                )
                cast(Any, asyncio.get_running_loop()).call_soon(
                    asyncio.create_task,
                    transport.feed_data(rej_frame),
                )

        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, reject_immediately)],
            protocol.PW_SERVICES,
        )
        rej_res = await service.gpio.subscribe_pin(99, enabled=True)
        assert rej_res["status"] == "error"
    finally:
        state.cleanup()


async def test_server_stream_error_and_reset_cleanup_branches(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    enqueue_fn = cast(Callable[[Any], None], _private_attribute(transport, "_enqueue_stream_event"))
    uninit_msg = MagicMock()
    uninit_msg.IsInitialized.return_value = False
    enqueue_fn(uninit_msg)
    assert runtime_state.serial_decode_errors == 1

    invoke_stream = cast(
        Callable[[Any, Any, str], Coroutine[Any, Any, bool]],
        _private_attribute(transport, "_invoke_server_stream_rpc"),
    )
    rpc_method = MagicMock()
    rpc_method.invoke.side_effect = RuntimeError("stream invoke error")
    assert not await invoke_stream(
        rpc_method,
        pb.PinSubscribeRequest(pin=13, enabled=True),
        "rpc.pb.GpioService/SubscribePins",
    )

    call = MagicMock()
    call.cancel.side_effect = RuntimeError("cancel error")

    def trigger_on_error(_req: Any, *, on_next: Any, on_completed: Any, on_error: Any) -> Any:
        _ = on_next, on_completed
        on_error(call, RuntimeError("stream aborted"))
        return call

    rpc_method.invoke.side_effect = trigger_on_error
    assert not await invoke_stream(
        rpc_method,
        pb.PinSubscribeRequest(pin=13, enabled=True),
        "rpc.pb.GpioService/SubscribePins",
    )

    rpc_method.invoke = MagicMock(return_value=call)
    assert await invoke_stream(
        rpc_method,
        pb.PinSubscribeRequest(pin=13, enabled=True),
        "rpc.pb.GpioService/SubscribePins",
    )
    enqueue_fn(pb.PinUpdateEvent(pin=1, value=1, timestamp_micros=1))
    await transport.reset()
    assert not _private_attribute(transport, "_active_stream_calls")

    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=16)
    mock_serial.flush = MagicMock()
    transport.serial = mock_serial
    runtime_config.serial_shared_secret = b""
    runtime_state.link_cipher = None
    ds_get_spec = protocol.get_operation("rpc.pb.DataStoreService/Get")
    assert ds_get_spec is not None
    assert ds_get_spec.service_id is not None
    assert ds_get_spec.method_id is not None
    mcu_req_frame = ui_frame(
        protocol.HDLC_ADDRESS_RPC,
        encode_rpc_packet(
            (ds_get_spec.service_id, ds_get_spec.method_id),
            pb.DatastoreGet(key="k"),
            call_id=77,
            channel_id=1,
            packet_type=int(PacketType.REQUEST),
        ),
    )
    assert await transport.send_rpc_message("rpc.pb.SystemService/LinkReset", pb.SubscribeRequest(), call_id=12)
    request_frame = next(iter(FrameDecoder().process(cast(bytes, mock_serial.write.call_args.args[0]))))
    request_packet = pw_packets.decode(request_frame.data)
    assert request_packet.type == PacketType.REQUEST
    assert request_packet.call_id == 12
    mock_serial.write.reset_mock()

    await transport.feed_data(mcu_req_frame)
    response = pb.DatastoreGetResponse(value=b"val")
    assert await transport.send_rpc_message("rpc.pb.DataStoreService/Get", response, call_id=None) is False
    assert mock_serial.write.call_count == 0
    assert await transport.send_rpc_message("rpc.pb.DataStoreService/Get", response, call_id=77)
    assert await transport.send_rpc_message("rpc.pb.DataStoreService/Get", response, call_id=78)
    assert await transport.send_rpc_message("rpc.pb.GpioService/SubscribePins", pb.PinUpdateEvent(), call_id=79)

    response_packets: list[RpcPacket] = []
    for write_call in mock_serial.write.call_args_list:
        written_raw = cast(bytes, write_call.args[0])
        out_frame = next(iter(FrameDecoder().process(written_raw)))
        response_packets.append(pw_packets.decode(out_frame.data))

    assert [packet.type for packet in response_packets] == [
        PacketType.RESPONSE,
        PacketType.RESPONSE,
        PacketType.SERVER_STREAM,
    ]
    assert [packet.call_id for packet in response_packets] == [77, 78, 79]

    await transport.reset()


async def test_pw_transfer_packets_from_mcu_reach_the_pigweed_client(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    """Regression: MCU pw_transfer chunks must reach the Manager's rpc client.

    pw.transfer.Transfer is not a project operation, so its server-stream
    packets were routed to the service dispatcher and dropped; every daemon
    transfer to the MCU timed out.
    """
    from pw_rpc import ids as pw_ids

    runtime_config.serial_shared_secret = b""
    service = AsyncMock(spec=BridgeService)
    transport = SerialTransport(runtime_config, runtime_state, service=service)
    process_packet = MagicMock()
    transport.rpc_client = cast(Any, MagicMock(process_packet=process_packet))
    chunk = RpcPacket(
        type=PacketType.SERVER_STREAM,
        channel_id=1,
        service_id=pw_ids.calculate("pw.transfer.Transfer"),
        method_id=pw_ids.calculate("Write"),
        call_id=8,
        payload=b"\x08\x01",
    ).SerializeToString()
    frame = MagicMock(data=chunk, address=protocol.HDLC_ADDRESS_RPC, raw_encoded=chunk)

    await transport.process_hdlc_frame(frame)

    process_packet.assert_called_once_with(chunk)
    service.handle_mcu_frame.assert_not_awaited()


async def test_mcu_rpc_response_routes_to_pigweed_client_without_local_call_table(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    runtime_config.serial_shared_secret = b""
    service = AsyncMock(spec=BridgeService)
    transport = SerialTransport(runtime_config, runtime_state, service=service)
    process_packet = MagicMock()
    transport.rpc_client = cast(Any, MagicMock(process_packet=process_packet))

    spec = protocol.get_operation("rpc.pb.ClockSyncService/ClockSync")
    assert spec is not None
    assert spec.service_id is not None
    assert spec.method_id is not None
    packet = RpcPacket(
        type=PacketType.RESPONSE,
        channel_id=protocol.HDLC_ADDRESS_RPC,
        service_id=spec.service_id,
        method_id=spec.method_id,
        call_id=37,
        payload=pb.ClockSyncResponse(host_time_us=123, mcu_time_us=456).SerializeToString(),
    ).SerializeToString()
    frame = MagicMock(data=packet, address=protocol.HDLC_ADDRESS_RPC, raw_encoded=packet)

    await transport.process_hdlc_frame(frame)

    packet_key = (lambda p: (p.channel_id, p.service_id, p.method_id, p.call_id))(pw_packets.decode(packet))
    cast(set[tuple[int, int, int, int]], transport.__dict__["_active_client_route_keys"]).add(packet_key)
    await transport.process_hdlc_frame(frame)

    process_packet.assert_called_once_with(packet)
    service.handle_mcu_frame.assert_not_awaited()
    assert not cast(set[tuple[int, int, int, int]], transport.__dict__["_active_client_route_keys"])


async def test_serial_transport_records_retry_failure_and_latency_metrics(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
) -> None:
    """SerialTransport populates retry, failure, and latency fields in DaemonMetrics."""
    runtime_config.serial_shared_secret = b""
    runtime_config.serial_retry_attempts = 2
    runtime_state.serial_tx_allowed.set()
    transport = SerialTransport(runtime_config, runtime_state, service=None)

    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=16)
    mock_serial.flush = MagicMock()
    transport.serial = mock_serial

    # 1. Raw console TX updates serial_latency_ms
    assert await transport.send_console(b"ping") is True
    assert runtime_state.metrics.serial_latency_ms > 0.0

    # 2. Unary RPC retry + timeout updates serial_retries and serial_failures
    assert (
        await transport.invoke_rpc(transport.rpcs.rpc.pb.SystemService.GetVersion, pb.SubscribeRequest(), timeout=0.01)
        is False
    )
    assert runtime_state.metrics.serial_retries == 1
    assert runtime_state.metrics.serial_failures == 1

    # 3. Successful unary RPC updates rpc_latency_ms and surfaces in DaemonMetrics snapshot
    sent_packets: list[bytes] = []

    async def loopback_writer(packet: bytes) -> bool:
        sent_packets.append(packet)
        req = pw_packets.decode(packet)
        resp_pkt = RpcPacket(
            type=PacketType.RESPONSE,
            channel_id=req.channel_id,
            service_id=req.service_id,
            method_id=req.method_id,
            call_id=req.call_id,
            status=Status.OK.value,
            payload=pb.VersionResponse(major=2, minor=8, patch=0).SerializeToString(),
        ).SerializeToString()
        await loopback.feed_data(ui_frame(protocol.HDLC_ADDRESS_RPC, resp_pkt))
        return True

    loopback = SerialTransport(runtime_config, runtime_state, service=None, rpc_packet_writer=loopback_writer)
    loopback.serial = mock_serial
    resp = await loopback.invoke_rpc(loopback.rpcs.rpc.pb.SystemService.GetVersion, pb.SubscribeRequest(), timeout=1.0)
    assert isinstance(resp, pb.VersionResponse)
    assert resp.major == 2
    assert runtime_state.metrics.rpc_latency_ms > 0.0

    snapshot = runtime_state.build_metrics_snapshot()
    assert snapshot.serial_retries == 1
    assert snapshot.serial_failures == 1
    assert snapshot.serial_latency_ms > 0.0
    assert snapshot.rpc_latency_ms > 0.0
    assert len(sent_packets) == 1


async def test_pw_rpc_client_tracks_multiple_streams_and_late_failures(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    first_call = MagicMock()
    second_call = MagicMock()
    callbacks: list[dict[str, Any]] = []
    rpc_method = MagicMock()

    def invoke(
        _request: Any,
        *,
        on_next: Any,
        on_completed: Any,
        on_error: Any,
    ) -> Any:
        callbacks.append(
            {
                "on_next": on_next,
                "on_completed": on_completed,
                "on_error": on_error,
            }
        )
        return first_call if len(callbacks) == 1 else second_call

    rpc_method.invoke.side_effect = invoke
    invoke_stream = cast(
        Callable[[Any, Any, str], Coroutine[Any, Any, bool]],
        _private_attribute(transport, "_invoke_server_stream_rpc"),
    )

    assert await invoke_stream(rpc_method, pb.PinSubscribeRequest(pin=1), "SubscribePins")
    assert await invoke_stream(rpc_method, pb.PinSubscribeRequest(pin=2), "SubscribePins")
    active_calls = cast(set[Any], _private_attribute(transport, "_active_stream_calls"))
    assert active_calls == {first_call, second_call}

    # A failure arriving after the initial acceptance window must still retire
    # the correct call instead of being hidden by the startup timeout.
    callbacks[0]["on_error"](first_call, RuntimeError("late stream failure"))
    assert active_calls == {second_call}

    completed_status = MagicMock()
    completed_status.ok.return_value = True
    callbacks[1]["on_completed"](second_call, completed_status)
    assert not active_calls
    assert transport.cancel_pin_stream() is False


@given(status=st.sampled_from([Status.UNAVAILABLE, Status.INTERNAL, Status.INVALID_ARGUMENT, Status.NOT_FOUND]))
async def test_rpc_status_requires_the_incoming_call_id(status: Status) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        writer = AsyncMock(return_value=True)
        transport = SerialTransport(config, state, None, rpc_packet_writer=writer)

        assert (
            await transport.send_rpc_message(
                "rpc.pb.SystemService/GetVersion",
                status=status,
            )
            is False
        )
        writer.assert_not_awaited()
    finally:
        state.cleanup()


@given(
    service_id=st.integers(1, 0xFFFF),
    method_id=st.integers(1, 0xFFFF),
    call_id=st.integers(1, 65535),
    status=st.sampled_from([Status.UNAVAILABLE, Status.INTERNAL, Status.NOT_FOUND]),
)
async def test_rpc_status_supports_explicit_service_method_ids(
    service_id: int, method_id: int, call_id: int, status: Status
) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        writer = AsyncMock(return_value=True)
        transport = SerialTransport(config, state, None, rpc_packet_writer=writer)

        assert await transport.send_rpc_message(
            (service_id, method_id),
            call_id=call_id,
            status=status,
        )
        assert writer.await_args is not None
        packet = pw_packets.decode(writer.await_args.args[0])
        assert packet.service_id == service_id
        assert packet.method_id == method_id
        assert packet.call_id == call_id
        assert packet.type == PacketType.SERVER_ERROR
    finally:
        state.cleanup()


@given(pin=st.integers(0, 63), value=st.integers(0, 1))
async def test_rpc_rejects_a_protobuf_message_with_the_wrong_method_type(pin: int, value: int) -> None:
    config = _make_config()
    config.serial_shared_secret = b""
    state = create_runtime_state(config)
    try:
        transport = SerialTransport(config, state, None)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        assert (
            await transport.send_rpc_message(
                "rpc.pb.SystemService/GetVersion",
                pb.PinUpdateEvent(pin=pin, value=value),
            )
            is False
        )
        mock_serial.write.assert_not_called()
    finally:
        state.cleanup()


@given(opaque=st.binary(min_size=1, max_size=64))
async def test_queue_rpc_packet_without_decoded_metadata_still_writes(opaque: bytes) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    try:
        writer = AsyncMock(return_value=True)
        transport = SerialTransport(config, state, None, rpc_packet_writer=writer)

        transport.queue_rpc_packet(opaque)
        await asyncio.sleep(0)

        writer.assert_awaited_once_with(opaque)
    finally:
        state.cleanup()


async def test_toggle_dtr_handles_serial_disappearing_before_worker_runs(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    transport.serial = MagicMock(spec=serial.Serial)

    async def run_after_disconnect(callback: Callable[[], None]) -> None:
        transport.serial = None
        callback()

    monkeypatch.setattr(asyncio, "to_thread", run_after_disconnect)
    await transport.toggle_dtr()
    assert transport.serial is None


async def test_stream_terminal_callbacks_are_idempotent(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    call = MagicMock()
    callbacks: list[dict[str, Any]] = []
    rpc_method = MagicMock()

    def invoke(
        _request: Any,
        *,
        on_next: Any,
        on_completed: Any,
        on_error: Any,
    ) -> Any:
        callbacks.append(
            {
                "on_next": on_next,
                "on_completed": on_completed,
                "on_error": on_error,
            }
        )
        return call

    rpc_method.invoke.side_effect = invoke
    invoke_stream = cast(
        Callable[[Any, Any, str], Coroutine[Any, Any, bool]],
        _private_attribute(transport, "_invoke_server_stream_rpc"),
    )

    assert await invoke_stream(rpc_method, pb.PinSubscribeRequest(pin=1), "SubscribePins")
    callbacks[0]["on_error"](call, RuntimeError("late failure"))
    callbacks[0]["on_error"](call, RuntimeError("duplicate failure"))

    assert await invoke_stream(rpc_method, pb.PinSubscribeRequest(pin=2), "SubscribePins")
    completed_status = MagicMock()
    completed_status.ok.return_value = True
    callbacks[1]["on_completed"](call, completed_status)
    callbacks[1]["on_completed"](call, completed_status)
    assert not cast(set[Any], _private_attribute(transport, "_active_stream_calls"))


@given(
    mcu_nonce=st.binary(max_size=protocol.HANDSHAKE_NONCE_LENGTH * 2).filter(
        lambda b: len(b) != protocol.HANDSHAKE_NONCE_LENGTH
    )
)
def test_handshake_response_tag_rejects_an_invalid_mcu_nonce_length(mcu_nonce: bytes) -> None:
    with pytest.raises(ValueError, match="invalid length"):
        SerialHandshakeManager.calculate_handshake_response_tag(
            b"shared-secret",
            b"h" * protocol.HANDSHAKE_NONCE_LENGTH,
            mcu_nonce,
        )


async def test_stop_cancels_active_stream_calls_before_closing_serial(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = SerialTransport(runtime_config, runtime_state, None)
    call = MagicMock()
    rpc_method = MagicMock()
    rpc_method.invoke.return_value = call
    invoke_stream = cast(
        Callable[[Any, Any, str], Coroutine[Any, Any, bool]],
        _private_attribute(transport, "_invoke_server_stream_rpc"),
    )

    # Register the stream through the transport's RPC invocation path rather
    # than mutating its private lifecycle registry from the test.
    assert await invoke_stream(rpc_method, pb.PinSubscribeRequest(pin=1), "SubscribePins")

    serial_port = MagicMock(spec=serial.Serial)
    transport.serial = serial_port

    async def run_in_thread(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", run_in_thread)

    await transport.stop()

    call.cancel.assert_called_once()
    serial_port.close.assert_called_once()


async def test_pw_transfer_manager_is_recreated_after_disconnect_and_reconnect(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """A reconnect must not reuse the pw_transfer Manager bound to the old RPC session."""
    first_manager = MagicMock()
    first_manager.read.return_value = b"before-disconnect"
    second_manager = MagicMock()
    second_manager.read.return_value = b"after-reconnect"
    manager_factory = mocker.patch(
        "mcubridge.transport.serial.PwTransferManager",
        side_effect=[first_manager, second_manager],
    )
    transport = SerialTransport(runtime_config, runtime_state, None)
    old_port = MagicMock(spec=serial.Serial)
    old_port.is_open = True
    transport.serial = old_port

    assert await transport.transfer_read(0x1001) == b"before-disconnect"
    old_manager = _private_attribute(transport, "_transfer_manager")
    assert old_manager is not None

    # This is the transfer-session cleanup performed by connect_and_run's
    # disconnect finalizer, after the old serial handle has been closed.
    old_port.is_open = False
    transport.serial = None
    await cast(Callable[[], Coroutine[Any, Any, None]], _private_attribute(transport, "_reset_transfer_session"))()
    assert _private_attribute(transport, "_transfer_manager") is None

    new_port = MagicMock(spec=serial.Serial)
    new_port.is_open = True
    transport.serial = new_port
    assert await transport.transfer_read(0x1001) == b"after-reconnect"

    assert manager_factory.call_count == 2
    assert _private_attribute(transport, "_transfer_manager") is not old_manager
    first_manager.read.assert_called_once_with(0x1001, initial_offset=0)
    second_manager.read.assert_called_once_with(0x1001, initial_offset=0)
    assert runtime_state.metrics.pw_transfer_reads == 2
    assert runtime_state.metrics.pw_transfer_bytes_read == len(b"before-disconnectafter-reconnect")


async def test_pw_transfer_session_reset_waits_for_active_transfer_worker(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """Disconnect cleanup cannot discard the manager while a blocking transfer still owns it."""
    import threading

    started = threading.Event()
    release = threading.Event()
    manager = MagicMock()

    def blocking_read(_resource_id: int, *, initial_offset: int = 0) -> bytes:
        started.set()
        assert release.wait(timeout=2.0)
        return b"complete"

    manager.read.side_effect = blocking_read
    mocker.patch("mcubridge.transport.serial.PwTransferManager", return_value=manager)
    transport = SerialTransport(runtime_config, runtime_state, None)
    port = MagicMock(spec=serial.Serial)
    port.is_open = True
    transport.serial = port

    transfer = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(started.wait, 1.0)

    reset_transfer_session = cast(
        Callable[[], Coroutine[Any, Any, None]],
        _private_attribute(transport, "_reset_transfer_session"),
    )
    reset = asyncio.create_task(reset_transfer_session())
    await asyncio.sleep(0)
    assert not reset.done()
    assert _private_attribute(transport, "_transfer_manager") is manager

    release.set()
    assert await transfer == b"complete"
    await reset
    assert _private_attribute(transport, "_transfer_manager") is None
    assert runtime_state.metrics.pw_transfer_reads == 1


async def test_reset_drains_rpc_writer_tasks_and_rejects_late_output(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    """Session teardown must not leave RPC writers running or accept late packets."""
    writer_started = asyncio.Event()
    writer_cancelled = asyncio.Event()

    async def blocking_writer(_packet: bytes) -> bool:
        writer_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            writer_cancelled.set()
            raise
        return True

    transport = SerialTransport(runtime_config, runtime_state, None, rpc_packet_writer=blocking_writer)
    packet = _make_rpc_packet(PacketType.REQUEST, call_id=901)

    transport.queue_rpc_packet(packet)
    await asyncio.wait_for(writer_started.wait(), timeout=1.0)
    assert len(cast(set[asyncio.Task[bool]], _private_attribute(transport, "_rpc_write_tasks"))) == 1

    await transport.reset(close_output=True)

    assert writer_cancelled.is_set()
    assert not _private_attribute(transport, "_rpc_write_tasks")
    assert _private_attribute(transport, "_rpc_output_enabled") is False

    # A callback already queued by a Pigweed worker after reset must be ignored.
    transport.queue_rpc_packet(packet)
    await asyncio.sleep(0)
    assert not _private_attribute(transport, "_rpc_write_tasks")


async def test_read_loop_drains_blocking_serial_read_after_repeated_cancellation(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    """Cancelling read_loop must wait for its pyserial executor thread to finish."""
    import threading

    started = threading.Event()
    release = threading.Event()
    mock_serial = MagicMock(spec=serial.Serial)

    def blocking_read(*_args: Any) -> bytes:
        started.set()
        release.wait(timeout=2.0)
        return b""

    mock_serial.read_until.side_effect = blocking_read
    transport = SerialTransport(runtime_config, runtime_state, None)
    reader = asyncio.create_task(transport.read_loop(mock_serial))
    assert await asyncio.to_thread(started.wait, 1.0)

    reader.cancel()
    await asyncio.sleep(0)
    reader.cancel()
    await asyncio.sleep(0)
    assert not reader.done()

    transport.stop_event.set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert reader.cancelled()


async def test_pw_transfer_repeated_cancellation_drains_worker_and_releases_role(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """Repeated caller cancellation cannot orphan a worker or overlap the MCU role."""
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def blocking_read(_resource_id: int, *, initial_offset: int = 0) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
            return b"cancelled-result"
        return b"next-result"

    manager = MagicMock()
    manager.read.side_effect = blocking_read
    mocker.patch("mcubridge.transport.serial.PwTransferManager", return_value=manager)

    transport = SerialTransport(runtime_config, runtime_state, None)
    port = MagicMock(spec=serial.Serial)
    port.is_open = True
    transport.serial = port

    first = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(started.wait, 1.0)

    first.cancel()
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)

    second = asyncio.create_task(transport.transfer_read(0x1001))
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    assert manager.read.call_count == 1
    assert _private_attribute(transport, "_transfer_lock").locked()
    assert runtime_state.metrics.pw_transfer_aborts == 0

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == b"next-result"

    assert calls == 2
    assert manager.read.call_count == 2
    assert runtime_state.metrics.pw_transfer_aborts == 1
    assert runtime_state.metrics.pw_transfer_reads == 1
    assert runtime_state.metrics.pw_transfer_bytes_read == len(b"next-result")
    assert runtime_state.metrics.pw_transfer_failures == 0
    assert not _private_attribute(transport, "_transfer_lock").locked()


async def test_pw_transfer_repeated_cancellation_drains_write_worker_and_releases_role(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """Repeated cancellation of a write drains its worker before another MCU transfer."""
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def blocking_write(_resource_id: int, data: bytes, *, initial_offset: int = 0) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
        assert data == b"next-write"
        assert initial_offset == 7

    manager = MagicMock()
    manager.write.side_effect = blocking_write
    mocker.patch("mcubridge.transport.serial.PwTransferManager", return_value=manager)

    transport = SerialTransport(runtime_config, runtime_state, None)
    port = MagicMock(spec=serial.Serial)
    port.is_open = True
    transport.serial = port

    first = asyncio.create_task(transport.transfer_write(0x1001, b"cancelled-write"))
    assert await asyncio.to_thread(started.wait, 1.0)

    first.cancel()
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)

    second = asyncio.create_task(transport.transfer_write(0x1001, b"next-write", offset=7))
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    assert manager.write.call_count == 1
    assert _private_attribute(transport, "_transfer_lock").locked()
    assert runtime_state.metrics.pw_transfer_aborts == 0

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second

    assert calls == 2
    assert manager.write.call_count == 2
    manager.write.assert_any_call(0x1001, b"cancelled-write", initial_offset=0)
    manager.write.assert_any_call(0x1001, b"next-write", initial_offset=7)
    assert runtime_state.metrics.pw_transfer_aborts == 1
    assert runtime_state.metrics.pw_transfer_writes == 1
    assert runtime_state.metrics.pw_transfer_bytes_written == len(b"next-write")
    assert runtime_state.metrics.pw_transfer_failures == 0
    assert not _private_attribute(transport, "_transfer_lock").locked()


async def test_pw_transfer_cancellation_drains_worker_failure_before_next_read(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """A worker failure after cancellation is consumed before the next transfer starts."""
    import threading

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def blocking_read(_resource_id: int, *, initial_offset: int = 0) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            assert release.wait(timeout=2.0)
            raise OSError("MCU transfer worker failed")
        return b"recovered"

    manager = MagicMock()
    manager.read.side_effect = blocking_read
    mocker.patch("mcubridge.transport.serial.PwTransferManager", return_value=manager)

    transport = SerialTransport(runtime_config, runtime_state, None)
    port = MagicMock(spec=serial.Serial)
    port.is_open = True
    transport.serial = port

    cancelled = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(started.wait, 1.0)

    cancelled.cancel()
    await asyncio.sleep(0)
    assert not cancelled.done()
    assert _private_attribute(transport, "_transfer_lock").locked()

    next_transfer = asyncio.create_task(transport.transfer_read(0x1001))
    await asyncio.sleep(0)
    assert manager.read.call_count == 1
    assert not next_transfer.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert await next_transfer == b"recovered"

    assert calls == 2
    assert manager.read.call_count == 2
    assert runtime_state.metrics.pw_transfer_aborts == 1
    assert runtime_state.metrics.pw_transfer_reads == 1
    assert runtime_state.metrics.pw_transfer_bytes_read == len(b"recovered")
    assert runtime_state.metrics.pw_transfer_failures == 0
    assert not _private_attribute(transport, "_transfer_lock").locked()


async def test_stop_waits_for_active_pw_transfer_worker_before_session_cleanup(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    """Transport shutdown cannot finish or discard the manager under an active worker."""
    import threading

    started = threading.Event()
    release = threading.Event()
    manager = MagicMock()

    def blocking_read(_resource_id: int, *, initial_offset: int = 0) -> bytes:
        started.set()
        assert release.wait(timeout=2.0)
        return b"shutdown-drained"

    manager.read.side_effect = blocking_read
    mocker.patch("mcubridge.transport.serial.PwTransferManager", return_value=manager)

    transport = SerialTransport(runtime_config, runtime_state, None)
    port = MagicMock(spec=serial.Serial)
    port.is_open = True
    transport.serial = port

    transfer = asyncio.create_task(transport.transfer_read(0x1001))
    assert await asyncio.to_thread(started.wait, 1.0)

    stop = asyncio.create_task(transport.stop())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not stop.done()
    assert _private_attribute(transport, "_transfer_lock").locked()
    assert _private_attribute(transport, "_transfer_manager") is manager

    release.set()
    assert await transfer == b"shutdown-drained"
    await stop

    assert port.close.called
    assert _private_attribute(transport, "_transfer_manager") is None
    assert not _private_attribute(transport, "_transfer_lock").locked()
    assert runtime_state.metrics.pw_transfer_reads == 1


async def test_toggle_dtr_skips_pseudo_terminal_modem_control(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_config.serial_port = "/dev/pts/99"
    transport = SerialTransport(runtime_config, runtime_state, None)
    transport.serial = MagicMock(spec=serial.Serial)
    to_thread = AsyncMock(side_effect=AssertionError("DTR worker must not run for a PTY"))
    monkeypatch.setattr(asyncio, "to_thread", to_thread)

    await transport.toggle_dtr()

    to_thread.assert_not_awaited()


def test_resolve_serial_url_accepts_empty_port_as_unconfigured() -> None:
    assert resolve_serial_url("") == ""


async def test_serial_transport_qemu_debug_logging_caches_env_flag_at_init(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QEMU_METRICS_DIR", "/tmp/qemu-metrics-probe")
    transport = SerialTransport(runtime_config, runtime_state, None)
    assert _private_attribute(transport, "_qemu_debug_logging") is True
    monkeypatch.delenv("QEMU_METRICS_DIR", raising=False)
    assert _private_attribute(transport, "_qemu_debug_logging") is True

    frame = ui_frame(protocol.HDLC_ADDRESS_CONSOLE, b"boot")
    await transport.feed_data(frame)
    assert runtime_state.metrics.serial_frames_received == 1


@given(call_id=st.integers(1, 65535), raw=st.binary(min_size=1, max_size=32))
async def test_send_rpc_message_rejects_unregistered_and_untyped_requests(call_id: int, raw: bytes) -> None:
    config = _make_config()
    config.serial_shared_secret = b""
    state = create_runtime_state(config)
    try:
        writer = AsyncMock(return_value=True)
        transport = SerialTransport(config, state, None, rpc_packet_writer=writer)
        mock_serial = MagicMock(spec=serial.Serial)
        mock_serial.is_open = True
        transport.serial = mock_serial

        assert not await transport.send_rpc_message(
            "unknown.Service/UnknownMethod",
            call_id=call_id,
            status=Status.UNAVAILABLE,
        )
        assert not await transport.send_rpc_message("unknown.Service/UnknownMethod", b"")
        assert not await transport.send_rpc_message("rpc.pb.SystemService/GetVersion", raw)
        writer.assert_not_awaited()
        mock_serial.write.assert_not_called()
    finally:
        state.cleanup()
