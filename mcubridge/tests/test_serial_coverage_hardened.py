"""SIL-2 Serial Transport Coverage Hardening Test Suite.

Genuinely exercises SerialTransport state transitions, packet encoding/decoding,
handshake state, baudrate fallback, DTR toggling, and framing error conditions.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import mcubridge.protocol.mcu_wire_pb2 as pb
from hypothesis import given, settings, strategies as st
import pytest
import serial
from pw_hdlc.encode import ui_frame
from pw_rpc import packets as pw_packets
from pw_rpc.internal.packet_pb2 import PacketType
from serial import SerialException
from mcubridge.config.settings import RuntimeConfig
from tests.rpc_packet_utils import encode_rpc_packet
from mcubridge.protocol import protocol
from mcubridge.protocol.protocol import Status
from mcubridge.security.security import LinkCipher, derive_link_keys
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.transport.serial import SerialTransport

_TEST_SECRET = b"coverage test shared secret"
_TEST_NONCE = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))


def _make_transport(tmp_path: Path | None = None) -> tuple[SerialTransport, Any, Any]:
    d = str(tmp_path or tempfile.mkdtemp())
    config = RuntimeConfig(
        topic_prefix="test/br",
        serial_port="/dev/null",
        serial_baud=115200,
        serial_safe_baud=57600,
        serial_fallback_threshold=3,
        cloud_spool_dir=d,
        allow_non_tmp_paths=True,
        serial_shared_secret=_TEST_SECRET,
    )
    state = create_runtime_state(config)
    host_to_mcu, mcu_to_host = derive_link_keys(_TEST_SECRET, _TEST_NONCE, bytes(range(16, 32)))
    state.link_cipher = LinkCipher(host_to_mcu, mcu_to_host)
    mock_serial = MagicMock(spec=serial.Serial)
    mock_serial.is_open = True
    mock_serial.write = MagicMock(return_value=10)
    mock_serial.flush = MagicMock()
    mock_serial.close = MagicMock()
    mock_serial.dtr = True
    mock_serial.baudrate = 115200

    transport = SerialTransport(config=config, state=state, service=None)
    transport.serial = mock_serial
    return transport, state, mock_serial


async def test_serial_transport_acknowledge(tmp_path: Path) -> None:
    transport, state, mock_serial = _make_transport(tmp_path)

    spec = protocol.get_operation("rpc.pb.GpioService/DigitalRead")
    assert spec is not None
    assert spec.service_id is not None
    assert spec.method_id is not None
    await transport.send_rpc_message(spec, call_id=42, status=Status.OK)
    assert mock_serial.write.called

    state.cleanup()


async def test_serial_transport_send_rpc_message(tmp_path: Path) -> None:
    transport, state, mock_serial = _make_transport(tmp_path)

    # 1. Normal send_rpc_message
    res = await transport.send_rpc_message("rpc.pb.GpioService/DigitalRead", pb.PinRead(pin=13), call_id=10)
    assert res is True
    assert mock_serial.write.called

    # 2. send_rpc_message with closed serial
    transport.serial = None
    res_none = await transport.send_rpc_message("rpc.pb.GpioService/DigitalRead", pb.PinRead())
    assert res_none is False

    # 3. send_rpc_message with write exception
    transport.serial = mock_serial
    mock_serial.write.side_effect = SerialException("device disconnected")
    res_err = await transport.send_rpc_message("rpc.pb.GpioService/DigitalRead", pb.PinRead())
    assert res_err is False

    state.cleanup()


async def test_serial_transport_encrypts_outgoing_rpc_and_incoming_console(tmp_path: Path) -> None:
    transport, state, mock_serial = _make_transport(tmp_path)
    secret = b"serial transport test secret"
    nonce = bytes(range(protocol.HANDSHAKE_NONCE_LENGTH))
    host_to_mcu, mcu_to_host = derive_link_keys(secret, nonce, bytes(range(16, 32)))
    transport.config.serial_shared_secret = secret
    state.link_cipher = LinkCipher(host_to_mcu, mcu_to_host)
    mcu_cipher = LinkCipher(mcu_to_host, host_to_mcu)

    assert await transport.send_rpc_message("rpc.pb.GpioService/DigitalRead", pb.PinRead(pin=13), call_id=7)
    encoded = mock_serial.write.call_args.args[0]
    outgoing_frame = next(iter(transport.decoder.process(encoded)))
    assert outgoing_frame.address == protocol.HDLC_ADDRESS_RPC
    decoded_request = mcu_cipher.decrypt(outgoing_frame.address, outgoing_frame.data)
    packet = pw_packets.decode(decoded_request)
    operation = protocol.get_operation("rpc.pb.GpioService/DigitalRead")
    assert operation is not None
    assert packet.type == PacketType.REQUEST
    assert packet.call_id == 7
    assert (packet.service_id, packet.method_id) == (operation.service_id, operation.method_id)
    assert pb.PinRead.FromString(packet.payload) == pb.PinRead(pin=13)

    service_mock = AsyncMock()
    transport.service = service_mock
    console_envelope = mcu_cipher.encrypt(protocol.HDLC_ADDRESS_CONSOLE, b"console output")
    await transport.feed_data(ui_frame(protocol.HDLC_ADDRESS_CONSOLE, console_envelope))
    service_mock.handle_mcu_frame.assert_awaited_once_with(
        "rpc.pb.ConsoleService/Write",
        0,
        pb.ConsoleWrite(data=b"console output"),
    )

    state.cleanup()


async def test_serial_transport_toggle_dtr(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    monkeypatch.setattr("time.sleep", MagicMock())
    transport, state, mock_serial = _make_transport(tmp_path)

    # 1. Success
    toggle_dtr: Callable[[], Awaitable[None]] = transport.toggle_dtr
    await toggle_dtr()
    assert mock_serial.dtr is True

    # 2. Error handling during DTR toggle
    type(mock_serial).dtr = PropertyMock(side_effect=SerialException("DTR error"))
    await toggle_dtr()

    state.cleanup()


async def test_serial_transport_baudrate_fallback(tmp_path: Path) -> None:
    transport, state, _ = _make_transport(tmp_path)

    check_fallback: Callable[[], Awaitable[None]] = transport.check_baudrate_fallback

    transport.consecutive_crc_errors = 1
    await check_fallback()
    assert transport.consecutive_crc_errors == 2

    # Trigger threshold (threshold = 3)
    transport.consecutive_crc_errors = 2
    await check_fallback()
    assert transport.consecutive_crc_errors == 0

    state.cleanup()


async def test_serial_transport_feed_data_hdlc_rpc(tmp_path: Path) -> None:
    transport, state, _ = _make_transport(tmp_path)
    service_mock = AsyncMock()
    transport.service = service_mock

    state.connection_fsm.synchronize()

    # Valid HDLC RPC frame
    host_to_mcu, mcu_to_host = derive_link_keys(_TEST_SECRET, _TEST_NONCE, bytes(range(16, 32)))
    mcu_cipher = LinkCipher(mcu_to_host, host_to_mcu)
    packet = encode_rpc_packet(
        "rpc.pb.GpioService/DigitalRead",
        pb.PinRead(pin=13),
        call_id=5,
    )
    envelope = mcu_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, packet)
    encoded = ui_frame(protocol.HDLC_ADDRESS_RPC, envelope)

    await transport.feed_data(encoded)
    service_mock.handle_mcu_frame.assert_awaited_once()
    assert state.serial_decode_errors == 0

    state.cleanup()


async def test_serial_transport_send_uses_pigweed_rpc(tmp_path: Path) -> None:
    from typing import cast

    from pw_rpc import callback_client
    from pw_rpc.client import Client as PwRpcClient
    from pw_rpc.descriptors import Channel as PwRpcChannel
    from pw_rpc.internal.packet_pb2 import RpcPacket

    transport, state, _ = _make_transport(tmp_path)
    try:
        outgoing: list[bytes] = []
        transport.rpc_client = PwRpcClient(
            cast(Any, callback_client).Impl(),
            [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, outgoing.append)],
            protocol.PW_SERVICES,
        )
        send_task = asyncio.create_task(
            transport.invoke_rpc(transport.rpcs.rpc.pb.GpioService.DigitalRead, pb.PinRead(pin=13))
        )
        for _ in range(100):
            if outgoing:
                break
            await asyncio.sleep(0)
        assert len(outgoing) == 1

        request = pw_packets.decode(outgoing[0])
        assert request.type == PacketType.REQUEST
        assert pb.PinRead.FromString(request.payload) == pb.PinRead(pin=13)

        response = pb.DigitalReadResponse(value=1)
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


@pytest.mark.asyncio
async def test_serial_transport_detokenizer_with_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    csv_file = tmp_path / "tokens.csv"
    csv_file.write_text('12345678,,"Booting system v2"\n', encoding="utf-8")
    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(csv_file))

    dt = SerialTransport.init_detokenizer()
    assert dt.database is not None
    # 0x12345678 in little-endian is \x78\x56\x34\x12
    detokenized = str(dt.detokenize(b"\x78\x56\x34\x12"))
    assert "Booting system v2" in detokenized


@pytest.mark.asyncio
async def test_serial_transport_loads_directory_token_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A packaged directory can combine token databases from multiple MCU targets."""
    database_dir = tmp_path / "token_databases"
    database_dir.mkdir()
    (database_dir / "samd21.pw_tokenizer.csv").write_text('12345678,          ,"","SAMD21 booted"\n', encoding="utf-8")
    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(database_dir))

    detokenizer = SerialTransport.init_detokenizer()

    assert detokenizer.database is not None
    assert "SAMD21 booted" in str(detokenizer.detokenize(b"\x78\x56\x34\x12"))


@pytest.mark.asyncio
async def test_serial_transport_loads_bundled_token_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OpenWrt package carries the firmware-matched token database with the daemon."""
    bundled_path = Path(__file__).resolve().parents[1] / "mcubridge" / "tokens.csv"
    assert bundled_path.is_file()
    monkeypatch.delenv("MCUBRIDGE_TOKEN_DATABASE", raising=False)
    monkeypatch.setattr(
        "mcubridge.transport.serial.DEFAULT_TOKEN_DATABASE_CANDIDATES",
        (bundled_path,),
    )

    detokenizer = SerialTransport.init_detokenizer()

    assert detokenizer.database is not None
    assert len(detokenizer.database) >= 100


@pytest.mark.asyncio
async def test_serial_transport_detokenizer_invalid_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_file = tmp_path / "invalid_tokens.csv"
    bad_file.write_text("invalid_not_hex,not_a_valid_token\n", encoding="utf-8")
    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(bad_file))

    bundled_path = Path(__file__).resolve().parents[1] / "mcubridge" / "tokens.csv"
    monkeypatch.setattr(
        "mcubridge.transport.serial.DEFAULT_TOKEN_DATABASE_CANDIDATES",
        (bundled_path,),
    )
    dt = SerialTransport.init_detokenizer()
    assert dt.database is not None
    assert len(dt.database) >= 100


@pytest.mark.asyncio
async def test_serial_transport_feed_hdlc_log_frame(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pw_tokenizer.tokens import pw_tokenizer_65599_hash

    fmt = "Phase2 log value=%d"
    token = pw_tokenizer_65599_hash(fmt)
    csv_file = tmp_path / "tokens.csv"
    csv_file.write_text(f'{token:08x},,"{fmt}"\n', encoding="utf-8")
    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(csv_file))

    state = RuntimeState()
    transport = SerialTransport(RuntimeConfig(serial_shared_secret=b"", allow_insecure_link=True), state, None)
    # 4-byte little-endian token + ZigZag varint for int 42 (84 = 0x54)
    log_payload = token.to_bytes(4, "little") + b"\x54"
    log_frame = ui_frame(protocol.HDLC_ADDRESS_LOG, log_payload)

    await transport.feed_data(log_frame)
    assert transport.detokenizer is not None
    assert transport.detokenizer.database is not None
    assert transport.decode_log_payload(log_payload) == "Phase2 log value=42"
    assert state.metrics.pw_log_frames_received == 1
    assert state.metrics.pw_log_detokenize_failures == 0

    # Also verify plain ASCII runtime diagnostic frames (such as MCU_STACK_WATERMARK)
    ascii_payload = b"MCU_STACK_WATERMARK arch=SAMD21 used=1824 budget=26112"
    ascii_frame = ui_frame(protocol.HDLC_ADDRESS_LOG, ascii_payload)
    await transport.feed_data(ascii_frame)
    assert transport.decode_log_payload(ascii_payload) == ascii_payload.decode("utf-8")
    assert state.metrics.pw_log_detokenize_failures == 0
    # And non-printable UTF-8 / non-UTF8 unknown binary payload fallbacks
    assert transport.decode_log_payload(b"\x01\x02\x03").startswith("$")
    binary_frame = ui_frame(protocol.HDLC_ADDRESS_LOG, b"\xff\xfe\xfd\xfc")
    await transport.feed_data(binary_frame)
    assert state.metrics.pw_log_detokenize_failures == 2
    state.cleanup()


@settings(max_examples=15)
@given(
    secret=st.binary(min_size=16, max_size=32),
    host_nonce=st.binary(min_size=16, max_size=16),
    mcu_nonce=st.binary(min_size=16, max_size=16),
    payload=st.binary(min_size=1, max_size=32),
)
def test_link_cipher_rpc_roundtrip_property(
    secret: bytes, host_nonce: bytes, mcu_nonce: bytes, payload: bytes
) -> None:
    host_cipher = LinkCipher.for_host(secret, host_nonce, mcu_nonce)
    host_to_mcu, mcu_to_host = derive_link_keys(secret, host_nonce, mcu_nonce)
    mcu_cipher = LinkCipher(mcu_to_host, host_to_mcu)
    encrypted = host_cipher.encrypt(protocol.HDLC_ADDRESS_RPC, payload)
    assert mcu_cipher.decrypt(protocol.HDLC_ADDRESS_RPC, encrypted) == payload
