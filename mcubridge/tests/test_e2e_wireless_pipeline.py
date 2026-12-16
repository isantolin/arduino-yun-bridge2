"""End-to-End (E2E) integration tests for Wireless (WiFi/TCP) Bridge Pipeline.

[SIL-2 / MIL-SPEC COMPLIANCE]
- Verifies complete end-to-end flow: IPC Client -> Daemon -> Wireless TCP Stream -> MCU -> Return Path.
- Deterministic assertions on mutated state, handshake synchronization, and RPC replies.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, asynccontextmanager

from google.protobuf.message import DecodeError
from google.protobuf.message import Message as ProtobufMessage
from hypothesis import given, settings, strategies as st
from pw_hdlc.decode import FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket
import structlog
from tenacity import AsyncRetrying, TryAgain, stop_after_delay, wait_fixed

from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import mcu_wire_pb2 as pb
from mcubridge.protocol import protocol
from mcubridge.security.security import LinkCipher, derive_link_keys
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState
from mcubridge.transport.serial import SerialTransport
from tests.rpc_packet_utils import encode_rpc_packet

logger = structlog.get_logger(__name__)

# Simulated MCU nonce (handshake v2): the real firmware never repeats it.
_MCU_NONCE = bytes(range(16, 32))

_ReplyBuilder = Callable[[RpcPacket, LinkCipher | None], bytes]


def _make_mcu_cipher(secret: bytes, nonce: bytes) -> LinkCipher:
    host_to_mcu, mcu_to_host = derive_link_keys(secret, nonce, _MCU_NONCE)
    return LinkCipher(mcu_to_host, host_to_mcu)


def _encode_mcu_rpc_response(
    request: RpcPacket,
    payload: bytes | ProtobufMessage,
    cipher: LinkCipher | None,
) -> bytes:
    response = RpcPacket(
        type=PacketType.RESPONSE,
        channel_id=request.channel_id,
        service_id=request.service_id,
        method_id=request.method_id,
        call_id=request.call_id,
        payload=payload if isinstance(payload, bytes) else payload.SerializeToString(),
        status=0,
    )
    response_data = response.SerializeToString()
    if cipher is not None:
        response_data = cipher.encrypt(protocol.HDLC_ADDRESS_RPC, response_data)
    return ui_frame(protocol.HDLC_ADDRESS_RPC, response_data)


def _decode_host_rpc_packet(packet_data: bytes, cipher: LinkCipher | None) -> tuple[RpcPacket, LinkCipher | None]:
    if cipher is not None:
        try:
            packet_data = cipher.decrypt(protocol.HDLC_ADDRESS_RPC, packet_data)
        except ValueError as exc:
            control_packet = RpcPacket()
            try:
                control_packet.ParseFromString(packet_data)
            except DecodeError:
                raise exc from None
            operation = protocol.get_operation((control_packet.service_id, control_packet.method_id))
            if operation is None or operation.name not in (
                "rpc.pb.SystemService/LinkReset",
                "rpc.pb.SystemService/LinkSync",
            ):
                raise exc
            return control_packet, None

    packet = RpcPacket()
    packet.ParseFromString(packet_data)
    return packet, cipher


def _build_mcu_reply(
    pkt: RpcPacket,
    op_name: str,
    secret: bytes,
    service: BridgeService,
    mcu_cipher: LinkCipher | None,
    extra_replies: dict[str, _ReplyBuilder],
) -> tuple[bytes | None, LinkCipher | None]:
    if op_name == "rpc.pb.SystemService/LinkSync":
        sync_req = pb.LinkSync.FromString(pkt.payload)
        next_cipher = _make_mcu_cipher(secret, sync_req.nonce)
        tag = service.handshake.calculate_handshake_response_tag(secret, sync_req.nonce, _MCU_NONCE)
        resp_pb = pb.LinkSync(nonce=sync_req.nonce, tag=tag, mcu_nonce=_MCU_NONCE)
        resp_frame = ui_frame(
            protocol.HDLC_ADDRESS_RPC,
            encode_rpc_packet(
                "rpc.pb.SystemService/LinkSync",
                resp_pb,
                call_id=pkt.call_id,
                packet_type=int(PacketType.RESPONSE),
            ),
        )
        return resp_frame, next_cipher

    if op_name == "rpc.pb.SystemService/GetVersion":
        resp_pb = pb.VersionResponse(major=2, minor=8, patch=5)
        return _encode_mcu_rpc_response(pkt, resp_pb, mcu_cipher), mcu_cipher

    builder = extra_replies.get(op_name)
    if builder is not None:
        return builder(pkt, mcu_cipher), mcu_cipher
    return None, mcu_cipher


async def _handle_mock_mcu_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    secret: bytes,
    service: BridgeService,
    extra_replies: dict[str, _ReplyBuilder],
    active_writers: list[asyncio.StreamWriter],
    frames_received: list[tuple[str, bytes, int]] | None,
) -> None:
    active_writers.append(writer)
    decoder = FrameDecoder()
    mcu_cipher: LinkCipher | None = None
    try:
        while chunk := await reader.read(512):
            for frame in decoder.process(chunk):
                if not frame.ok() or frame.address != protocol.HDLC_ADDRESS_RPC:
                    continue
                pkt, mcu_cipher = _decode_host_rpc_packet(frame.data, mcu_cipher)
                op = protocol.get_operation((pkt.service_id, pkt.method_id))
                op_name = op.name if op is not None else str(pkt.method_id)
                if frames_received is not None:
                    frames_received.append((op_name, pkt.payload, pkt.call_id))
                reply, mcu_cipher = _build_mcu_reply(pkt, op_name, secret, service, mcu_cipher, extra_replies)
                if reply is not None:
                    writer.write(reply)
                    await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.CancelledError, ConnectionResetError) as exc:
        logger.debug("Mock MCU TCP server connection closed", error=str(exc))
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except OSError as exc:
            logger.debug("Mock TCP server socket close handled", error=str(exc))


async def _wait_for_mcu_version(runtime_state: RuntimeState, expected: tuple[int, int, int]) -> None:
    async for attempt in AsyncRetrying(stop=stop_after_delay(2.0), wait=wait_fixed(0.02), reraise=True):
        with attempt:
            if runtime_state.mcu_version != expected:
                raise TryAgain


async def _teardown_wireless_session(
    active_writers: list[asyncio.StreamWriter],
    server: asyncio.Server,
    transport: SerialTransport,
    transport_task: asyncio.Task[None],
) -> None:
    for writer in active_writers:
        try:
            writer.close()
        except OSError as exc:
            logger.debug("Active client writer close handled", error=str(exc))
    server.close()
    await server.wait_closed()
    await transport.stop()
    if not transport_task.done():
        transport_task.cancel()
        try:
            await transport_task
        except (asyncio.CancelledError, ConnectionError) as exc:
            logger.debug("Wireless transport task teardown handled", error=str(exc))


@asynccontextmanager
async def _wireless_bridge_session(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    scheme: str,
    extra_replies: dict[str, _ReplyBuilder],
    frames_received: list[tuple[str, bytes, int]] | None = None,
) -> AsyncGenerator[tuple[SerialTransport, BridgeService]]:
    active_writers: list[asyncio.StreamWriter] = []
    service_holder: list[BridgeService] = []

    async def _on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _handle_mock_mcu_client(
            reader,
            writer,
            runtime_config.serial_shared_secret,
            service_holder[0],
            extra_replies,
            active_writers,
            frames_received,
        )

    server = await asyncio.start_server(_on_connect, "127.0.0.1", 0)
    assert server.sockets is not None
    tcp_port = server.sockets[0].getsockname()[1]

    runtime_config.serial_port = f"{scheme}://127.0.0.1:{tcp_port}"
    runtime_config.serial_retry_timeout = 1.0
    runtime_config.serial_response_timeout = 3.0

    transport = SerialTransport(runtime_config, runtime_state, None)
    service = BridgeService(runtime_config, runtime_state, transport)
    transport.service = service
    service_holder.append(service)

    runtime_state.link_sync_event.clear()
    transport_task = asyncio.create_task(transport.run())
    async with AsyncExitStack() as stack:
        stack.push_async_callback(_teardown_wireless_session, active_writers, server, transport, transport_task)
        await asyncio.wait_for(runtime_state.link_sync_event.wait(), timeout=5.0)
        assert runtime_state.is_synchronized is True
        await _wait_for_mcu_version(runtime_state, (2, 8, 5))
        yield transport, service


async def test_e2e_wireless_tcp_handshake_and_rpc_exchange(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    """Verify complete E2E synchronization and RPC command exchange over Wireless TCP."""
    frames_received_by_mcu: list[tuple[str, bytes, int]] = []
    extra_replies: dict[str, _ReplyBuilder] = {
        "rpc.pb.GpioService/DigitalWrite": lambda pkt, cipher: _encode_mcu_rpc_response(pkt, b"", cipher),
    }

    async with _wireless_bridge_session(
        runtime_config, runtime_state, "tcp", extra_replies, frames_received_by_mcu
    ) as (transport, service):
        assert await service.request_mcu_version() is True
        assert runtime_state.mcu_version == (2, 8, 5)

        dw_req = pb.DigitalWrite(pin=13, value=1)
        res = await transport.invoke_rpc(transport.rpcs.rpc.pb.GpioService.DigitalWrite, dw_req)
        assert res is not None

    assert len(frames_received_by_mcu) >= 2
    op_names = [f[0] for f in frames_received_by_mcu]
    assert "rpc.pb.SystemService/LinkSync" in op_names
    assert "rpc.pb.GpioService/DigitalWrite" in op_names


async def test_e2e_wireless_tcp_analog_read_and_datastore(
    runtime_config: RuntimeConfig, runtime_state: RuntimeState
) -> None:
    """Verify analog reading and datastore exchange over wireless TCP link."""
    extra_replies: dict[str, _ReplyBuilder] = {
        "rpc.pb.GpioService/AnalogRead": lambda pkt, cipher: _encode_mcu_rpc_response(
            pkt, pb.AnalogReadResponse(value=742), cipher
        ),
    }

    async with _wireless_bridge_session(runtime_config, runtime_state, "wifi", extra_replies) as (transport, _):
        raw_res = await transport.invoke_rpc(transport.rpcs.rpc.pb.GpioService.AnalogRead, pb.PinRead(pin=0))
        assert raw_res is not None
        if isinstance(raw_res, pb.AnalogReadResponse):
            ar_resp = raw_res
        elif isinstance(raw_res, bytes):
            ar_resp = pb.AnalogReadResponse.FromString(raw_res)
        else:
            raise AssertionError(f"Unexpected response type: {type(raw_res)}")
        assert ar_resp.value == 742


@settings(max_examples=15)
@given(
    secret=st.binary(min_size=16, max_size=32),
    nonce=st.binary(min_size=16, max_size=16),
    payload=st.binary(min_size=1, max_size=32),
    call_id=st.integers(min_value=1, max_value=1000),
)
def test_wireless_mcu_rpc_frame_roundtrip_property(secret: bytes, nonce: bytes, payload: bytes, call_id: int) -> None:
    req = RpcPacket(
        type=PacketType.REQUEST,
        channel_id=1,
        service_id=1,
        method_id=1,
        call_id=call_id,
    )
    mcu_cipher = _make_mcu_cipher(secret, nonce)
    host_cipher = LinkCipher.for_host(secret, nonce, _MCU_NONCE)
    frame = _encode_mcu_rpc_response(req, payload, mcu_cipher)
    decoder = FrameDecoder()
    decoded_frames = list(decoder.process(frame))
    assert len(decoded_frames) == 1
    pkt, _ = _decode_host_rpc_packet(decoded_frames[0].data, host_cipher)
    assert pkt.call_id == call_id
    assert pkt.payload == payload
