import asyncio
import datetime
import ipaddress
import socket
import ssl
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pw_hdlc.decode
import pw_hdlc.encode
from hypothesis import given, strategies as st
import pytest
from mcubridge_client import GatewayClient, GatewayConnection, cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
from mcubridge.protocol.gateway import gateway_control_pb2
from mcubridge.protocol.topics import topic_path
from pw_status import Status as PwStatus
from mcubridge_client.definitions import (
    build_bridge_args,
)
from mcubridge_client.env import dump_client_env, is_openwrt, read_uci_general
from mcubridge_client.protocol import CLOUD_DEFAULT_TOPIC_PREFIX, DEFAULT_CLOUD_HOST, DEFAULT_CLOUD_PORT, Topic
from mcubridge_client.spi import SpiDevice


@pytest.fixture
def mock_grpc() -> tuple[MagicMock, MagicMock]:
    mock_channel = MagicMock(spec=GatewayConnection)

    mock_stub = MagicMock(spec=GatewayClient)
    mock_stub.DigitalWrite = AsyncMock()
    mock_stub.AnalogWrite = AsyncMock()
    mock_stub.DatastorePut = AsyncMock()
    mock_stub.push_bytes_to_device = AsyncMock(return_value=7)
    mock_stub.fetch_bytes_from_device = AsyncMock(return_value=b"content")
    mock_stub.AnalogRead = AsyncMock()
    mock_stub.PinSubscribe = AsyncMock()
    return mock_channel, mock_stub


async def test_client_connect_disconnect(mock_grpc: tuple[MagicMock, MagicMock]) -> None:
    mock_channel, mock_stub = mock_grpc
    assert mock_channel is not None
    assert mock_stub is not None


async def test_client_analog_read_timeout(mock_grpc: tuple[MagicMock, MagicMock]) -> None:
    _, mock_stub = mock_grpc
    mock_fn = cast(AsyncMock, mock_stub.AnalogRead)
    mock_fn.side_effect = TimeoutError("RPC timeout")
    msg = mcu_wire_pb2.PinRead(pin=0)
    with pytest.raises(TimeoutError):
        await mock_stub.AnalogRead(msg)


async def _verify_client_stub_dispatch(pin: int, val: int, key: str, payload: bytes) -> bool:
    mock_stub = MagicMock(spec=GatewayClient)
    digital_write = AsyncMock()
    analog_write = AsyncMock()
    push_bytes = AsyncMock(return_value=len(payload))
    mock_stub.DigitalWrite = digital_write
    mock_stub.AnalogWrite = analog_write
    mock_stub.DatastorePut = AsyncMock(return_value=cloud_gateway_pb2.GenericResponse(status="ok"))
    mock_stub.push_bytes_to_device = push_bytes
    mock_stub.PinSubscribe = AsyncMock(return_value=mcu_wire_pb2.PinSubscribeResponse(pin=pin, success=True))

    d_msg = mcu_wire_pb2.DigitalWrite(pin=pin, value=val & 1)
    await mock_stub.DigitalWrite(d_msg)
    digital_write.assert_awaited_once_with(d_msg)

    a_msg = mcu_wire_pb2.AnalogWrite(pin=pin, value=val)
    await mock_stub.AnalogWrite(a_msg)
    analog_write.assert_awaited_once_with(a_msg)

    ds_msg = mcu_wire_pb2.DatastorePut(key=key, value=payload)
    ds_res = cast(cloud_gateway_pb2.GenericResponse, await mock_stub.DatastorePut(ds_msg))
    assert ds_res.status == "ok"

    await mock_stub.push_bytes_to_device(payload, "test.txt")
    push_bytes.assert_awaited_once_with(payload, "test.txt")

    sub_msg = mcu_wire_pb2.PinSubscribeRequest(
        pin=pin,
        mode=config_schema_pb2.PinModeType.PIN_INPUT,
        interval_ms=100,
        hysteresis=1,
        enabled=True,
    )
    sub_res = cast(mcu_wire_pb2.PinSubscribeResponse, await mock_stub.PinSubscribe(sub_msg))
    assert sub_res.pin == pin
    assert sub_res.success is True
    return True


@given(
    pin=st.integers(min_value=0, max_value=255),
    val=st.integers(min_value=0, max_value=255),
    key=st.text(min_size=1, max_size=24),
    payload=st.binary(max_size=128),
)
def test_client_stub_dispatch_property(pin: int, val: int, key: str, payload: bytes) -> None:
    assert asyncio.run(_verify_client_stub_dispatch(pin, val, key, payload))


def test_client_defaults_match_generated_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCUBRIDGE_GATEWAY_HOST", raising=False)
    monkeypatch.delenv("MCUBRIDGE_CLOUD_HOST", raising=False)
    monkeypatch.delenv("MCUBRIDGE_GATEWAY_PORT", raising=False)
    monkeypatch.delenv("MCUBRIDGE_CLOUD_PORT", raising=False)

    assert Topic.PREFIX == CLOUD_DEFAULT_TOPIC_PREFIX
    assert Topic.build("evt", "rpc.pb.SystemService", "VersionResponse") == topic_path(
        CLOUD_DEFAULT_TOPIC_PREFIX, "evt", "rpc.pb.SystemService", "VersionResponse"
    )
    args = build_bridge_args(device_id="dev1")
    assert args["host"] == DEFAULT_CLOUD_HOST
    assert args["port"] == DEFAULT_CLOUD_PORT
    assert args["topic_prefix"] == CLOUD_DEFAULT_TOPIC_PREFIX


def test_env_functions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1. is_openwrt with forced env and real file
    monkeypatch.setenv("MCUBRIDGE_FORCE_UCI", "1")
    assert is_openwrt() is True

    monkeypatch.delenv("MCUBRIDGE_FORCE_UCI", raising=False)
    fake_release = tmp_path / "openwrt_release"
    fake_release.touch()
    assert is_openwrt(release_file=fake_release) is True
    assert is_openwrt(release_file=tmp_path / "nonexistent", version_file=tmp_path / "nonexistent2") is False

    # 2. read_uci_general when not openwrt
    assert read_uci_general() == {}

    # 2b. read_uci_general when openwrt but find_spec is None
    def _mock_find_spec(_name: str) -> None:
        return None

    monkeypatch.setenv("MCUBRIDGE_FORCE_UCI", "1")
    monkeypatch.setattr("importlib.util.find_spec", _mock_find_spec)
    assert read_uci_general() == {}

    # 2c. read_uci_general when openwrt and mcubridge.config.common is loaded
    monkeypatch.undo()
    monkeypatch.setenv("MCUBRIDGE_FORCE_UCI", "1")
    uci_res = read_uci_general()
    assert isinstance(uci_res, dict)
    assert "serial_baud" in uci_res
    monkeypatch.delenv("MCUBRIDGE_FORCE_UCI", raising=False)

    # 3. read_uci_general when get_uci_config is not callable
    assert read_uci_general(config_getter=cast(Any, "not_callable")) == {}

    # 4. read_uci_general when get_uci_config raises OSError
    def _raise_oserror() -> dict[str, Any]:
        raise OSError("disk error")

    assert read_uci_general(config_getter=_raise_oserror) == {}

    # 5. read_uci_general with valid config filtering internal keys
    res = read_uci_general(config_getter=lambda: {"port": "50051", ".hidden": "x", "_priv": "y"})
    assert res == {"port": "50051"}

    # 6. dump_client_env
    logs: list[str] = []
    fake_logger = MagicMock()

    def _capture_log(msg: str) -> None:
        logs.append(msg)

    fake_logger.info = _capture_log
    dump_client_env(fake_logger)
    assert len(logs) == 4
    assert "MCU Bridge client configuration" in logs[0]


async def test_spi_device_transfer() -> None:
    MagicMock(spec=GatewayConnection)
    mock_stub = MagicMock(spec=GatewayClient)
    mock_spi_config = AsyncMock()
    mock_stub.SpiConfigure = mock_spi_config
    mock_stub.SpiBegin = AsyncMock()
    mock_stub.SpiEnd = AsyncMock()
    mock_stub.SpiTransfer = AsyncMock(return_value=mcu_wire_pb2.SpiTransfer(data=b"\xaa\xbb"))

    dev = SpiDevice(mock_stub)

    # Transfer with bytes while inactive (should call begin() automatically)
    assert not dev.is_active
    res1 = await dev.transfer(b"\x01\x02")
    assert dev.is_active
    assert res1 == b"\xaa\xbb"
    # The bus must be started on the MCU before it is configured and used.
    mock_stub.SpiBegin.assert_awaited_once()
    mock_spi_config.assert_awaited_once()

    # Transfer with sequence/list of ints while active
    res2 = await dev.transfer([0x03, 0x04])
    assert res2 == b"\xaa\xbb"

    # End releases the bus on the MCU exactly once.
    await dev.end()
    assert not dev.is_active
    mock_stub.SpiEnd.assert_awaited_once()
    await dev.end()
    mock_stub.SpiEnd.assert_awaited_once()


class FakeCall:
    """Stand-in for pw_rpc's callback_client Call: the unary response lives on the call."""

    def __init__(self, response: Any = None) -> None:
        self.response = response


def _fake_create_connection(sock: Any) -> Callable[..., Any]:
    def _connect(_address: Any, timeout: float = 10.0) -> Any:
        return sock

    return _connect


def _write_self_signed_localhost_cert(tmp_path: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "localhost.crt"
    key_path = tmp_path / "localhost.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _serve_tls_echo(
    listener: socket.socket,
    server_ctx: ssl.SSLContext,
    frame_count: int,
    server_received: list[bytes],
    server_errors: list[BaseException],
) -> None:
    try:
        raw_conn, _ = listener.accept()
        with server_ctx.wrap_socket(raw_conn, server_side=True) as tls_conn:
            tls_conn.settimeout(5.0)
            decoder = pw_hdlc.decode.FrameDecoder()
            while len(server_received) < frame_count and (chunk := tls_conn.recv(4096)):
                for frame in decoder.process(chunk):
                    if frame.ok() and frame.address == 1:
                        server_received.append(frame.data)
                        tls_conn.sendall(pw_hdlc.encode.ui_frame(1, frame.data))
    except (OSError, ValueError) as exc:
        server_errors.append(exc)
    finally:
        listener.close()


@contextmanager
def _tls_echo_server(
    tmp_path: Path, frame_count: int
) -> Generator[tuple[int, ssl.SSLContext, list[bytes], list[BaseException]]]:
    cert_path, key_path = _write_self_signed_localhost_cert(tmp_path)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(str(cert_path), str(key_path))

    client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(cert_path))
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server_received: list[bytes] = []
    server_errors: list[BaseException] = []
    srv_thread = threading.Thread(
        target=_serve_tls_echo,
        args=(listener, server_ctx, frame_count, server_received, server_errors),
        daemon=True,
    )
    srv_thread.start()
    try:
        yield port, client_ctx, server_received, server_errors
    finally:
        srv_thread.join(timeout=5.0)


def test_gateway_connection_raw_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_srv, sock_cli = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(sock_cli))

    sock_cli.settimeout(10.0)
    conn = GatewayConnection("127.0.0.1", 8443)
    assert conn.running is True
    assert sock_cli.gettimeout() == 0.0
    conn.send_frame(b"ping")
    assert len(sock_srv.recv(1024)) > 0

    packet_received = threading.Event()

    def _on_packet(*_args: Any) -> None:
        packet_received.set()

    conn.rpc_client.process_packet = MagicMock(side_effect=_on_packet)
    sock_srv.sendall(pw_hdlc.encode.ui_frame(1, b"\x08\x01"))
    assert packet_received.wait(timeout=1.0)

    sock_srv.sendall(pw_hdlc.encode.ui_frame(2, b"log_data"))
    conn.close()
    conn.send_frame(b"after-close")
    sock_srv.settimeout(1.0)
    assert sock_srv.recv(16) == b""
    sock_srv.close()
    sock_cli.close()


def test_gateway_connection_close_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_sock = MagicMock()
    mock_sock.fileno.side_effect = OSError("closed")
    mock_sock.shutdown.side_effect = OSError("not connected")
    mock_sock.close.side_effect = OSError("close error")
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(mock_sock))

    conn_err = GatewayConnection("127.0.0.1", 8443)
    conn_err.close()
    mock_sock.setblocking.assert_called_once_with(False)
    mock_sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    mock_sock.close.assert_called_once_with()


def test_gateway_connection_tls13_concurrent_echo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    frame_count = 40
    client_received: list[bytes] = []
    done_event = threading.Event()

    def _on_packet(pkt: bytes) -> None:
        client_received.append(pkt)
        if len(client_received) >= frame_count:
            done_event.set()

    with ExitStack() as stack:
        port, client_ctx, server_received, server_errors = stack.enter_context(_tls_echo_server(tmp_path, frame_count))
        conn_tls = GatewayConnection("127.0.0.1", port, ssl_context=client_ctx)
        stack.callback(conn_tls.close)
        monkeypatch.setattr(conn_tls.rpc_client, "process_packet", _on_packet)

        expected = [f"tls-frame-{i:03d}".encode() for i in range(frame_count - 1)]
        expected.append(b"L" * 9000)
        for payload in expected:
            conn_tls.send_frame(payload)

        assert done_event.wait(timeout=5.0), f"Only received {len(client_received)}/{frame_count} TLS frames"
        assert client_received == expected
        assert server_received == expected
        assert not server_errors


async def test_gateway_client_dispatch_lifecycle() -> None:
    mock_conn = MagicMock()
    client = GatewayClient(mock_conn, target_device_id="yun-01")

    # 1. Success dispatch
    def _invoke_success(req: Any, on_completed: Any = None, on_error: Any = None) -> None:
        assert req.target_device_id == "yun-01"
        assert req.operation == "rpc.pb.GpioService/DigitalWrite"
        resp = gateway_control_pb2.DispatchResponse(
            status_code=0,
            response_payload=mcu_wire_pb2.Empty().SerializeToString(),
        )
        if on_completed:
            on_completed(FakeCall(resp), PwStatus.OK)

    mock_dispatch = MagicMock()
    mock_dispatch.invoke = _invoke_success
    mock_conn.rpc_client.channel.return_value.rpcs.mcubridge.gateway.GatewayControl.Dispatch = mock_dispatch

    res_bytes = await client.dispatch("rpc.pb.GpioService/DigitalWrite", mcu_wire_pb2.DigitalWrite(pin=13, value=1))
    assert res_bytes == mcu_wire_pb2.Empty().SerializeToString()

    # 2. Error dispatch (status not ok)
    def _invoke_error(req: Any, on_completed: Any = None, on_error: Any = None) -> None:
        if on_error:
            on_error(FakeCall(), PwStatus.INTERNAL)

    mock_dispatch.invoke = _invoke_error
    with pytest.raises(RuntimeError, match="Pigweed RPC dispatch failed"):
        await client.dispatch("rpc.pb.GpioService/DigitalWrite")

    # Only canonical operation names are accepted; other spellings never reach the wire.
    for bad in ("GpioService/DigitalWrite", "DigitalWrite", "rpc.pb.GpioService/Nope"):
        with pytest.raises(ValueError, match="Unknown operation"):
            await client.dispatch(bad)


async def test_gateway_client_health() -> None:
    mock_conn = MagicMock()
    client = GatewayClient(mock_conn, target_device_id="yun-01")

    # 1. Health success
    def _invoke_health_ok(on_completed: Any = None, on_error: Any = None) -> None:
        resp = gateway_control_pb2.HealthResponse(ready=True, active_device_sessions=1, active_client_sessions=1)
        if on_completed:
            on_completed(FakeCall(resp), PwStatus.OK)

    mock_health = MagicMock()
    mock_health.invoke = _invoke_health_ok
    mock_conn.rpc_client.channel.return_value.rpcs.mcubridge.gateway.GatewayControl.Health = mock_health

    health = await client.Health()
    assert health.ready is True
    assert health.active_device_sessions == 1
    assert health.active_client_sessions == 1

    # 2. Health error (on_error callback)
    def _invoke_health_err(on_completed: Any = None, on_error: Any = None) -> None:
        if on_error:
            on_error(FakeCall(), PwStatus.UNAVAILABLE)

    mock_health.invoke = _invoke_health_err
    with pytest.raises(RuntimeError, match="Health check failed"):
        await client.Health()

    # 3. Health error (non-OK on_completed status)
    def _invoke_health_non_ok(on_completed: Any = None, on_error: Any = None) -> None:
        if on_completed:
            on_completed(FakeCall(None), PwStatus.PERMISSION_DENIED)

    mock_health.invoke = _invoke_health_non_ok
    with pytest.raises(RuntimeError, match="Health check failed: Status.PERMISSION_DENIED"):
        await client.Health()


async def test_gateway_client_all_convenience_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_conn = MagicMock()
    client = GatewayClient(mock_conn, target_device_id="yun-01")

    responses: dict[str, Callable[[Any], bytes]] = {
        "rpc.pb.GpioService/DigitalWrite": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.GpioService/DigitalRead": lambda _req: mcu_wire_pb2.DigitalReadResponse(value=1).SerializeToString(),
        "rpc.pb.GpioService/AnalogWrite": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.GpioService/AnalogRead": lambda _req: mcu_wire_pb2.AnalogReadResponse(value=512).SerializeToString(),
        "rpc.pb.GpioService/SetPinMode": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.GpioService/SubscribePins": lambda req: mcu_wire_pb2.PinSubscribeResponse(
            pin=req.pin, success=True
        ).SerializeToString(),
        "rpc.pb.ConsoleService/Write": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.DataStoreService/Put": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.DataStoreService/Get": lambda _req: mcu_wire_pb2.DatastoreGetResponse(
            value=b"stored"
        ).SerializeToString(),
        "rpc.pb.MailboxService/Push": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.MailboxService/Read": lambda _req: mcu_wire_pb2.MailboxReadResponse(content=b"msg").SerializeToString(),
        "rpc.pb.ProcessService/RunAsync": lambda _req: mcu_wire_pb2.ProcessRunAsyncResponse(pid=42).SerializeToString(),
        "rpc.pb.ProcessService/Poll": lambda _req: mcu_wire_pb2.ProcessPollResponse(
            finished=True, exit_code=0
        ).SerializeToString(),
        "rpc.pb.ProcessService/Kill": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.FileSystemService/Remove": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.SpiService/Begin": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.SpiService/End": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.SpiService/SetConfig": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
        "rpc.pb.SpiService/Transfer": lambda req: mcu_wire_pb2.SpiTransferResponse(data=req.data).SerializeToString(),
        "rpc.pb.SystemService/GetVersion": lambda _req: mcu_wire_pb2.VersionResponse(
            major=2, minor=8, patch=9
        ).SerializeToString(),
        "rpc.pb.SystemService/GetFreeMemory": lambda _req: mcu_wire_pb2.FreeMemoryResponse(
            value=1155
        ).SerializeToString(),
        "rpc.pb.SystemService/EnterBootloader": lambda _req: mcu_wire_pb2.Empty().SerializeToString(),
    }

    async def _mock_dispatch(operation: str, req: Any = None, timeout_ms: int = 5000) -> bytes:
        factory = responses.get(operation)
        if factory is not None:
            return factory(req)
        raise NotImplementedError(f"Unhandled {operation}")

    monkeypatch.setattr(client, "dispatch", _mock_dispatch)

    res_dw = await client.DigitalWrite(mcu_wire_pb2.DigitalWrite(pin=13, value=1))
    assert isinstance(res_dw, mcu_wire_pb2.Empty)

    res_dr = await client.DigitalRead(mcu_wire_pb2.PinRead(pin=13))
    assert res_dr.value == 1

    res_aw = await client.AnalogWrite(mcu_wire_pb2.AnalogWrite(pin=3, value=128))
    assert isinstance(res_aw, mcu_wire_pb2.Empty)

    res_ar = await client.AnalogRead(mcu_wire_pb2.PinRead(pin=0))
    assert res_ar.value == 512

    res_pm = await client.SetPinMode(mcu_wire_pb2.PinMode(pin=13, mode=config_schema_pb2.PinModeType.PIN_OUTPUT))
    assert isinstance(res_pm, mcu_wire_pb2.Empty)

    res_ps = await client.PinSubscribe(mcu_wire_pb2.PinSubscribeRequest(pin=7, enabled=True))
    assert res_ps.pin == 7
    assert res_ps.success is True

    res_cw = await client.ConsoleWrite(mcu_wire_pb2.ConsoleWrite(data=b"ping"))
    assert isinstance(res_cw, mcu_wire_pb2.Empty)

    res_dp = await client.DatastorePut(mcu_wire_pb2.DatastorePut(key="k", value=b"v"))
    assert isinstance(res_dp, mcu_wire_pb2.Empty)

    res_dg = await client.DatastoreGet(mcu_wire_pb2.DatastoreGet(key="k"))
    assert res_dg.value == b"stored"

    res_mp = await client.MailboxPush(mcu_wire_pb2.MailboxPush(data=b"hello"))
    assert isinstance(res_mp, mcu_wire_pb2.Empty)

    res_mr = await client.MailboxRead(mcu_wire_pb2.SubscribeRequest())
    assert res_mr.content == b"msg"

    res_pra = await client.ProcessRunAsync(mcu_wire_pb2.ProcessRunAsync(command="echo hi"))
    assert res_pra.pid == 42

    res_pp = await client.ProcessPoll(mcu_wire_pb2.ProcessPoll(pid=42))
    assert res_pp.finished is True
    assert res_pp.exit_code == 0

    res_pk = await client.ProcessKill(mcu_wire_pb2.ProcessKill(pid=42))
    assert isinstance(res_pk, mcu_wire_pb2.Empty)

    res_fr = await client.FileRemove(mcu_wire_pb2.FileRemove(path="a.txt"))
    assert isinstance(res_fr, mcu_wire_pb2.Empty)

    assert isinstance(await client.SpiBegin(mcu_wire_pb2.SubscribeRequest()), mcu_wire_pb2.Empty)
    assert isinstance(await client.SpiEnd(mcu_wire_pb2.SubscribeRequest()), mcu_wire_pb2.Empty)

    res_sc = await client.SpiConfigure(mcu_wire_pb2.SpiConfig(frequency=1000000))
    assert isinstance(res_sc, mcu_wire_pb2.Empty)

    res_st = await client.SpiTransfer(mcu_wire_pb2.SpiTransfer(data=b"\xde\xad"))
    assert res_st.data == b"\xde\xad"

    res_ver = await client.GetVersion(mcu_wire_pb2.SubscribeRequest())
    assert res_ver.major == 2
    assert res_ver.minor == 8
    assert res_ver.patch == 9

    res_mem = await client.GetFreeMemory(mcu_wire_pb2.SubscribeRequest())
    assert res_mem.value == 1155

    res_boot = await client.EnterBootloader(mcu_wire_pb2.EnterBootloader(magic=0xDEADBEEF))
    assert isinstance(res_boot, mcu_wire_pb2.Empty)


def test_gateway_connection_close_unblocks_reader_without_lock_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready_sock, peer_sock = socket.socketpair()
    entered_recv = threading.Event()
    shutdown_event = threading.Event()

    class _BlockingRecvSocket:
        def setblocking(self, _flag: bool) -> None:
            return None

        def fileno(self) -> int:
            return ready_sock.fileno()

        def recv(self, _size: int) -> bytes:
            entered_recv.set()
            if not shutdown_event.wait(timeout=5.0):
                raise TimeoutError("reader was not interrupted by socket shutdown")
            raise OSError("socket shut down")

        def shutdown(self, _how: int) -> None:
            shutdown_event.set()

        def close(self) -> None:
            ready_sock.close()

    fake_sock = _BlockingRecvSocket()
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(fake_sock))
    conn = GatewayConnection("127.0.0.1", 8443)
    try:
        peer_sock.sendall(b"wake-reader")
        assert entered_recv.wait(timeout=1.0), "reader did not enter recv()"
        started = time.monotonic()
        conn.close()
        assert time.monotonic() - started < 1.0
        assert not conn.reader_thread.is_alive()
        assert shutdown_event.is_set()
    finally:
        conn.close()
        peer_sock.close()


def test_gateway_connection_reader_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_srv, sock_cli = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(sock_cli))
    conn = GatewayConnection("127.0.0.1", 8443)
    try:
        sock_srv.close()
        conn.reader_thread.join(timeout=2)
        assert not conn.reader_thread.is_alive()
    finally:
        conn.close()
        sock_srv.close()
        sock_cli.close()


def test_gateway_connection_tls_handshake_failure_closes_raw_socket(tmp_path: Path) -> None:
    cert_path, _ = _write_self_signed_localhost_cert(tmp_path)
    client_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(cert_path))
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    accepted = threading.Event()

    def _reject_tls() -> None:
        try:
            conn_raw, _ = listener.accept()
            accepted.set()
            with conn_raw:
                conn_raw.sendall(b"not-a-tls-record")
        finally:
            listener.close()

    srv_thread = threading.Thread(target=_reject_tls, daemon=True)
    srv_thread.start()
    try:
        with pytest.raises(ssl.SSLError):
            GatewayConnection("127.0.0.1", port, ssl_context=client_ctx, timeout=2.0)
        assert accepted.is_set()
    finally:
        srv_thread.join(timeout=2.0)


def test_gateway_connection_send_frame_retries_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_srv, sock_cli = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(sock_cli))
    conn = GatewayConnection("127.0.0.1", 8443)
    try:
        # 1. Partial writes + SSLWantReadError + SSLWantWriteError + BlockingIOError all retry
        # until the complete HDLC frame is sent.
        attempts = 0
        sent_chunks = bytearray()

        class _FlakySendSocket:
            def fileno(self) -> int:
                return sock_cli.fileno()

            def send(self, data: memoryview) -> int:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise ssl.SSLWantReadError()
                if attempts == 2:
                    raise ssl.SSLWantWriteError()
                if attempts == 3:
                    raise BlockingIOError()
                chunk = bytes(data[:3])
                sent_chunks.extend(chunk)
                return len(chunk)

            def shutdown(self, _how: int) -> None:
                return None

            def close(self) -> None:
                return None

        def _ready_select(
            r: list[Any], w: list[Any], _x: list[Any], _t: float
        ) -> tuple[list[Any], list[Any], list[Any]]:
            return (r, w, [])

        flaky_sock = _FlakySendSocket()
        conn.running = False
        conn.reader_thread.join(timeout=2.0)
        monkeypatch.setattr(conn, "sock", flaky_sock)
        monkeypatch.setattr("mcubridge_client.client.select.select", _ready_select)

        conn.send_frame(b"retry-payload")
        assert bytes(sent_chunks) == pw_hdlc.encode.ui_frame(1, b"retry-payload")
        assert attempts > 4

        # 2. Zero-byte send signals peer disconnect.
        def _send_zero(_data: memoryview) -> int:
            return 0

        monkeypatch.setattr(flaky_sock, "send", _send_zero)
        with pytest.raises(ConnectionError, match="Gateway socket closed during send"):
            conn.send_frame(b"eof")

        # 3. select() OSError during retry exits cleanly (e.g. concurrent close).
        select_errors = 0

        def _raise_want_write(_data: memoryview) -> int:
            raise BlockingIOError()

        def _raise_select_err(*_args: Any) -> Any:
            nonlocal select_errors
            select_errors += 1
            raise OSError("bad fd")

        monkeypatch.setattr(flaky_sock, "send", _raise_want_write)
        monkeypatch.setattr("mcubridge_client.client.select.select", _raise_select_err)
        conn.send_frame(b"closed-mid-wait")
        assert select_errors == 1

        # 4. Deadline expiry raises TimeoutError.
        clock = iter([100.0, 120.0])
        monkeypatch.setattr("mcubridge_client.client.time.monotonic", lambda: next(clock))
        with pytest.raises(TimeoutError, match="Timed out sending Gateway HDLC frame"):
            conn.send_frame(b"timeout")
    finally:
        conn.close()
        sock_srv.close()
        sock_cli.close()


def test_gateway_connection_reader_idle_retry_and_recv_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sock_srv, sock_cli = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(sock_cli))

    select_calls = 0
    recv_calls = 0

    def _fake_select(
        r: list[Any], w: list[Any], _x: list[Any], timeout: float
    ) -> tuple[list[Any], list[Any], list[Any]]:
        nonlocal select_calls
        select_calls += 1
        if select_calls == 1:
            return ([], [], [])
        return (r, [], [])

    class _FlakyRecvSocket:
        def setblocking(self, _flag: bool) -> None:
            return None

        def fileno(self) -> int:
            return sock_cli.fileno()

        def recv(self, _size: int) -> bytes:
            nonlocal recv_calls
            recv_calls += 1
            if recv_calls == 1:
                raise BlockingIOError()
            raise OSError("connection reset")

        def shutdown(self, _how: int) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(socket, "create_connection", _fake_create_connection(_FlakyRecvSocket()))
    monkeypatch.setattr("mcubridge_client.client.select.select", _fake_select)
    conn = GatewayConnection("127.0.0.1", 8443)
    try:
        conn.reader_thread.join(timeout=2.0)
        assert not conn.reader_thread.is_alive()
        assert select_calls >= 3
        assert recv_calls == 2
    finally:
        conn.close()
        sock_srv.close()
        sock_cli.close()


async def test_gateway_client_dispatch_timeout_and_lazy_transfer_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_conn = MagicMock()
    mock_conn.rpc_client.channel.return_value.rpcs.mcubridge.gateway.GatewayControl.Dispatch.invoke = MagicMock()
    client = GatewayClient(mock_conn, target_device_id="dev-timeout", default_timeout_ms=10)

    # Exercise lazy PwTransferManager creation when no manager is injected.
    created_mgr = MagicMock()
    created_mgr.read.return_value = b"lazy-transfer"
    monkeypatch.setattr("mcubridge_client.client.PwTransferManager", MagicMock(return_value=created_mgr))
    assert await client.transfer_read(7) == b"lazy-transfer"
    created_mgr.read.assert_called_once_with(7)

    # Exercise dispatch() and Health() timeout error handling.
    async def _raise_timeout(awaitable: Any, timeout: float) -> Any:
        del timeout
        awaitable.cancel()
        raise TimeoutError("rpc timed out")

    mock_conn.rpc_client.channel.return_value.rpcs.mcubridge.gateway.GatewayControl.Health.invoke = MagicMock()
    monkeypatch.setattr("mcubridge_client.client.asyncio.wait_for", _raise_timeout)
    with pytest.raises(TimeoutError, match="rpc timed out"):
        await client.dispatch("rpc.pb.SystemService/GetVersion")
    with pytest.raises(TimeoutError, match="rpc timed out"):
        await client.Health()


async def test_gateway_client_duplicate_callbacks() -> None:
    mock_conn = MagicMock()
    mock_rpcs = MagicMock()
    mock_conn.rpc_client.channel.return_value.rpcs = mock_rpcs

    captured_completed: Any = None
    captured_error: Any = None

    def mock_invoke(req: Any, on_completed: Any = None, on_error: Any = None) -> None:
        nonlocal captured_completed, captured_error
        captured_completed = on_completed
        captured_error = on_error

    mock_rpcs.mcubridge.gateway.GatewayControl.Dispatch.invoke.side_effect = mock_invoke
    client = GatewayClient(mock_conn, target_device_id="dev-test")

    async def call_dispatch() -> bytes:
        return await client.dispatch("rpc.pb.SystemService/GetVersion", request=None)

    task = asyncio.create_task(call_dispatch())
    await asyncio.sleep(0.01)
    assert captured_completed is not None
    assert captured_error is not None

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.response_payload = b"ok"
    call = FakeCall(mock_resp)

    captured_completed(call, PwStatus.OK)
    captured_completed(call, PwStatus.OK)
    captured_error(call, PwStatus.INTERNAL)

    res = await task
    assert res == b"ok"


async def test_gateway_client_dispatch_error_status_codes() -> None:
    mock_conn = MagicMock()
    mock_rpcs = MagicMock()
    mock_conn.rpc_client.channel.return_value.rpcs = mock_rpcs
    client = GatewayClient(mock_conn, target_device_id="dev-test")

    for status_code, exc_cls in ((403, PermissionError), (404, RuntimeError), (500, RuntimeError)):
        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.response_payload = b""

        def _invoke(_req: Any, on_completed: Any = None, on_error: Any = None, resp: Any = mock_resp) -> None:
            on_completed(FakeCall(resp), PwStatus.OK)

        mock_rpcs.mcubridge.gateway.GatewayControl.Dispatch.invoke.side_effect = _invoke
        with pytest.raises(exc_cls, match=str(status_code)):
            await client.dispatch("rpc.pb.SystemService/GetVersion")


async def test_gateway_client_health_duplicate_callbacks() -> None:
    mock_conn = MagicMock()
    mock_rpcs = MagicMock()
    mock_conn.rpc_client.channel.return_value.rpcs = mock_rpcs

    captured_completed: Any = None
    captured_error: Any = None

    def mock_invoke(on_completed: Any = None, on_error: Any = None) -> None:
        nonlocal captured_completed, captured_error
        captured_completed = on_completed
        captured_error = on_error

    mock_rpcs.mcubridge.gateway.GatewayControl.Health.invoke.side_effect = mock_invoke
    client = GatewayClient(mock_conn, target_device_id="dev-test")

    task = asyncio.create_task(client.Health())
    await asyncio.sleep(0.01)

    mock_resp = MagicMock()
    call = FakeCall(mock_resp)

    captured_completed(call, PwStatus.OK)
    captured_completed(call, PwStatus.OK)
    captured_error(call, PwStatus.INTERNAL)

    res = await task
    assert res == mock_resp


async def test_gateway_client_transfer_read_and_write() -> None:
    mock_conn = MagicMock()
    mock_transfer_service = MagicMock()
    mock_conn.rpc_client.channel.return_value.rpcs.pw.transfer.Transfer = mock_transfer_service
    mock_manager = MagicMock()
    mock_manager.read.return_value = b"transfer_data"
    mock_manager.write.return_value = None
    client = GatewayClient(mock_conn, target_device_id="dev-test", transfer_manager=mock_manager)

    read_data = await client.transfer_read(1)
    assert read_data == b"transfer_data"
    mock_manager.read.assert_called_once_with(1)

    await client.transfer_write(1, b"new_data")
    mock_manager.write.assert_called_once_with(1, b"new_data")


async def test_gateway_client_timeout_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_conn = MagicMock()
    # 1. Explicit default_timeout_ms
    c1 = GatewayClient(mock_conn, target_device_id="dev-1", default_timeout_ms=45000)
    assert c1.default_timeout_ms == 45000

    # 2. Environment variable MCUBRIDGE_CLIENT_TIMEOUT_MS
    monkeypatch.setenv("MCUBRIDGE_CLIENT_TIMEOUT_MS", "25000")
    c2 = GatewayClient(mock_conn, target_device_id="dev-2")
    assert c2.default_timeout_ms == 25000

    # 3. Default fallback (30000ms)
    monkeypatch.delenv("MCUBRIDGE_CLIENT_TIMEOUT_MS", raising=False)
    c3 = GatewayClient(mock_conn, target_device_id="dev-3")
    assert c3.default_timeout_ms == 30000

    # 4. Invalid environment variable raises descriptive ValueError
    monkeypatch.setenv("MCUBRIDGE_CLIENT_TIMEOUT_MS", "not_a_number")
    with pytest.raises(ValueError, match="Invalid MCUBRIDGE_CLIENT_TIMEOUT_MS"):
        GatewayClient(mock_conn, target_device_id="dev-4")


async def _verify_file_transfer_round_trip(payload: bytes, resource_id: int) -> bool:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        mock_manager = MagicMock()
        mock_manager.read.return_value = payload
        client = GatewayClient(MagicMock(), target_device_id="dev-test", transfer_manager=mock_manager)
        ok_resp = cloud_gateway_pb2.FileTransferSyncResponse(
            success=True, bytes_transferred=len(payload), message="OK"
        ).SerializeToString()
        mock_dispatch = AsyncMock(return_value=ok_resp)
        client.dispatch = mock_dispatch

        local_file = tmp_path / "local.txt"
        local_file.write_bytes(payload)
        assert await client.push_file_to_device(local_file, "/etc/config/test.txt", resource_id=resource_id) == len(
            payload
        )
        mock_manager.write.assert_called_with(resource_id, payload)
        assert mock_dispatch.call_args[0][0] == "rpc.pb.FileTransferService/PushToLinux"
        assert mock_dispatch.call_args[0][1].resource_id == resource_id

        dest_file = tmp_path / "subdir" / "dest.txt"
        assert await client.fetch_file_from_device("/var/log/messages", dest_file, resource_id=resource_id) == len(
            payload
        )
        assert dest_file.read_bytes() == payload
        assert mock_dispatch.call_args[0][0] == "rpc.pb.FileTransferService/FetchFromLinux"

        assert await client.push_bytes_to_device(payload, "/tmp/bytes.bin", resource_id=resource_id) == len(payload)
        assert await client.fetch_bytes_from_device("/tmp/bytes.bin", resource_id=resource_id) == payload
    return True


@given(payload=st.binary(max_size=256), resource_id=st.integers(min_value=1, max_value=16))
def test_gateway_client_file_transfer_round_trip_property(payload: bytes, resource_id: int) -> None:
    assert asyncio.run(_verify_file_transfer_round_trip(payload, resource_id))


async def _verify_file_transfer_failure(direction: str, err_msg: str) -> bool:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        client = GatewayClient(MagicMock(), target_device_id="dev-test", transfer_manager=MagicMock())
        fail_resp = cloud_gateway_pb2.FileTransferSyncResponse(
            success=False, bytes_transferred=0, message=err_msg
        ).SerializeToString()
        client.dispatch = AsyncMock(return_value=fail_resp)

        if direction == "push":
            local_file = tmp_path / "local.txt"
            local_file.write_bytes(b"fail data")
            with pytest.raises(RuntimeError, match="Push to Linux device failed:"):
                await client.push_file_to_device(local_file, "/etc/config/test.txt")
            return True

        with pytest.raises(RuntimeError, match="Fetch from Linux device failed:"):
            await client.fetch_file_from_device("/var/log/missing", tmp_path / "dest.txt")
    return True


@given(
    direction=st.sampled_from(["push", "fetch"]),
    err_msg=st.text(alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd", "Zs")), min_size=1, max_size=32),
)
def test_gateway_client_file_transfer_failure_property(direction: str, err_msg: str) -> None:
    assert asyncio.run(_verify_file_transfer_failure(direction, err_msg))
