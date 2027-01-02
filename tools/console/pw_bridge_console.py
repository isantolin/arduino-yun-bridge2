#!/usr/bin/env python3
"""Interactive Pigweed console for Arduino MCU Bridge 2.

Connects directly to an MCU serial device, PTY (simavr/Renode/QEMU), or TCP
socket endpoint using upstream Pigweed ``pw_hdlc``, ``pw_rpc``,
``pw_tokenizer``, ``pw_metric``, and ``pw_console.PwConsoleEmbed``.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import select
import socket
import ssl
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any, Final, cast
from urllib.parse import urlparse

import pw_hdlc.rpc
import serial
import typer
from google.protobuf.message import DecodeError as ProtobufDecodeError
from pw_console.embed import PwConsoleEmbed
from pw_hdlc.decode import Frame, FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_metric import metric_parser
from pw_metric_proto import metric_service_pb2
from pw_rpc import packets as pw_packets
from pw_rpc.callback_client.errors import RpcError, RpcTimeout
from pw_rpc.callback_client.impl import Impl as PwCallbackClientImpl
from pw_rpc.client import Client as PwRpcClient
from pw_rpc.console_tools.console import ClientInfo, flattened_rpc_completions
from pw_rpc.descriptors import Channel as PwRpcChannel, RpcIds, Service as PwRpcService, Services as PwRpcServices
from pw_rpc.internal.packet_pb2 import PacketType
from pw_stream.stream_readers import CancellableReader
from pw_tokenizer import detokenize, elf_reader
from pw_tokenizer.tokens import DatabaseFormatError
from pw_transfer import transfer_pb2

from mcubridge.config.settings import get_config_source, load_runtime_config
from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2, protocol
from mcubridge.security.security import LinkCipher
from mcubridge.services.handshake import SerialHandshakeManager
from mcubridge.transport.serial import (
    DEFAULT_TOKEN_DATABASE_CANDIDATES,
    decode_tokenized_log_payload,
    resolve_serial_url,
)
from tools.emulation.emulation_runner import resolve_firmware_token_database

APP_TITLE: Final[str] = "Arduino MCU Bridge 2 Console"
DEFAULT_CHANNEL_ID: Final[int] = protocol.HDLC_ADDRESS_RPC
DEFAULT_DEVICE: Final[str] = "/dev/ttyATH0"
DEFAULT_METRICS_TIMEOUT_S: Final[float] = 2.0
DEFAULT_READ_SIZE: Final[int] = 4096
DEFAULT_SOCKET_TIMEOUT_S: Final[float] = 5.0
MCU_LOG_LOGGER_NAME: Final[str] = "mcubridge.console.mcu"
MCU_CONSOLE_LOGGER_NAME: Final[str] = "mcubridge.console.stream"
HOST_LOG_LOGGER_NAME: Final[str] = "mcubridge.console.host"

_LINK_RESET_SPEC: Final = protocol.BY_NAME["rpc.pb.SystemService/LinkReset"]
_LINK_SYNC_SPEC: Final = protocol.BY_NAME["rpc.pb.SystemService/LinkSync"]
_PYSERIAL_URL_SCHEMES: Final[tuple[str, ...]] = ("loop://", "rfc2217://", "hwgrep://", "spy://", "alt://")
_HOST_LOGGER = logging.getLogger(HOST_LOG_LOGGER_NAME)
_GATEWAY_METRIC_SERVICES = PwRpcServices(
    [PwRpcService.from_descriptor(desc) for desc in cast(Any, metric_service_pb2).DESCRIPTOR.services_by_name.values()]
)


def _require_rpc_ids(service_id: int | None, method_id: int | None) -> tuple[int, int]:
    """Validate the generated operation descriptor and normalize fixed32 IDs."""
    if service_id is None or method_id is None:
        raise RuntimeError("Pigweed operation descriptor is missing its RPC identifiers")
    return service_id & 0xFFFFFFFF, method_id & 0xFFFFFFFF


_LINK_RESET_IDS: Final = _require_rpc_ids(_LINK_RESET_SPEC.service_id, _LINK_RESET_SPEC.method_id)
_LINK_SYNC_IDS: Final = _require_rpc_ids(_LINK_SYNC_SPEC.service_id, _LINK_SYNC_SPEC.method_id)


def resolve_console_endpoint(device: str) -> str:
    """Resolve a serial path, pyserial URL, or TCP endpoint into a canonical URL."""
    clean = device.strip()
    if not clean or clean.startswith(_PYSERIAL_URL_SCHEMES):
        return clean
    return resolve_serial_url(clean)


@dataclass(frozen=True, slots=True)
class BridgeTransport:
    """Active Pigweed stream reader and frame writer bound to a device link."""

    endpoint: str
    resolved_url: str
    reader: CancellableReader
    writer: Callable[[bytes], Any]
    closer: Callable[[], None]
    read_chunk: Callable[[int], bytes]
    flush: Callable[[], None]

    def close(self) -> None:
        """Deterministically cancel pending reads and close the underlying link."""
        for label, fn in (("reader cancel", self.reader.cancel_read), ("transport close", self.closer)):
            try:
                fn()
            except (AttributeError, OSError, RuntimeError) as exc:
                _HOST_LOGGER.debug("Ignoring %s error during teardown: %s", label, exc)


def load_rpc_protos() -> list[ModuleType]:
    """Return compiled Protobuf modules exposed to the Pigweed RPC client."""
    return [mcu_wire_pb2, config_schema_pb2, cloud_gateway_pb2, transfer_pb2, metric_service_pb2]


def list_rpc_service_names(protos: Sequence[ModuleType] | None = None) -> list[str]:
    """Return sorted fully qualified RPC service names from loaded proto modules."""
    modules = list(protos) if protos is not None else load_rpc_protos()
    return sorted(
        {
            str(svc.full_name)
            for mod in modules
            if (desc := getattr(mod, "DESCRIPTOR", None)) is not None
            for svc in desc.services_by_name.values()
        }
    )


def resolve_token_database_path(token_database: Path | None = None, *, firmware: Path | None = None) -> Path | None:
    """Resolve the active Pigweed token database path with explicit priority."""
    if token_database is not None:
        return token_database
    if firmware is not None and (resolved := resolve_firmware_token_database(firmware)) is not None:
        return resolved
    if env_path := os.environ.get("MCUBRIDGE_TOKEN_DATABASE"):
        return Path(env_path)
    return next((c for c in DEFAULT_TOKEN_DATABASE_CANDIDATES if c.is_file()), None)


def build_detokenizer(
    token_database: Path | None = None, *, firmware: Path | None = None
) -> tuple[detokenize.Detokenizer, Path | None]:
    """Load a Pigweed Detokenizer from a CSV, binary, or ELF database."""
    resolved = resolve_token_database_path(token_database, firmware=firmware)
    if resolved is None:
        return detokenize.Detokenizer(), None
    if not resolved.is_file():
        if token_database is not None:
            raise FileNotFoundError(f"Token database not found: {resolved}")
        _HOST_LOGGER.warning("Configured Pigweed token database does not exist: %s", resolved)
        return detokenize.Detokenizer(), None
    try:
        return detokenize.Detokenizer(resolved), resolved
    except (OSError, ValueError, TypeError, DatabaseFormatError, elf_reader.FileDecodeError) as exc:
        if token_database is not None:
            raise ValueError(f"Failed to load token database '{resolved}': {exc}") from exc
        _HOST_LOGGER.warning("Failed to load Pigweed token database '%s': %s", resolved, exc)
        return detokenize.Detokenizer(), None


def decode_hdlc_log_frame(payload: bytes, detokenizer: detokenize.Detokenizer) -> str:
    """Detokenize a Pigweed HDLC log frame payload or preserve printable UTF-8 text."""
    return decode_tokenized_log_payload(payload, detokenizer)


def make_log_frame_handler(detokenizer: detokenize.Detokenizer, mcu_logger: logging.Logger) -> Callable[[bytes], str]:
    """Create an HDLC_ADDRESS_LOG frame callback that emits into the MCU Logs pane."""

    def _handle_log(payload: bytes) -> str:
        decoded = decode_hdlc_log_frame(payload, detokenizer)
        mcu_logger.info("%s", decoded)
        return decoded

    return _handle_log


def make_console_frame_handler(console_logger: logging.Logger) -> Callable[[Frame], str]:
    """Create an HDLC_ADDRESS_CONSOLE frame callback for raw MCU console streams."""

    def _handle_console(frame: Frame) -> str:
        try:
            text = frame.data.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            text = frame.data.hex()
        console_logger.info("%s", text)
        return text

    return _handle_console


def collect_metrics_tree(
    rpcs: Any, detokenizer: detokenize.Detokenizer, *, timeout_s: float = DEFAULT_METRICS_TIMEOUT_S
) -> dict[str, Any]:
    """Query ``pw.metric.proto.MetricService`` and return detokenized nested metrics."""
    try:
        parsed: object = cast(Any, metric_parser).parse_metrics(rpcs, detokenizer, timeout_s)
    except (RpcError, RpcTimeout) as exc:
        _HOST_LOGGER.warning("MetricService.Get failed: %s", exc)
        return {}
    return dict(cast(dict[str, Any], parsed)) if isinstance(parsed, dict) else {}


def open_gateway_tls_socket(
    host: str,
    port: int,
    *,
    cafile: Path,
    certfile: Path,
    keyfile: Path,
    timeout_s: float = DEFAULT_METRICS_TIMEOUT_S,
) -> ssl.SSLSocket:
    """Open a mutually authenticated TLS 1.3 socket to ``mcubridge-gateway-cpp``."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(cafile))
    ctx.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
    raw_sock = socket.create_connection((host, port), timeout=timeout_s)
    try:
        return ctx.wrap_socket(raw_sock, server_hostname=host)
    except OSError:
        raw_sock.close()
        raise


def fetch_gateway_metrics(
    host: str,
    port: int,
    *,
    cafile: Path,
    certfile: Path,
    keyfile: Path,
    token_database: Path | None = None,
    timeout_s: float = DEFAULT_METRICS_TIMEOUT_S,
) -> dict[str, Any]:
    """Query ``pw.metric.proto.MetricService/Get`` over mTLS 1.3 + HDLC + pw_rpc."""
    detokenizer, _ = build_detokenizer(token_database=token_database)
    sock = open_gateway_tls_socket(host, port, cafile=cafile, certfile=certfile, keyfile=keyfile, timeout_s=timeout_s)
    sock.settimeout(0.05)
    io_lock, stop_event, decoder = threading.Lock(), threading.Event(), FrameDecoder()
    errors: list[OSError] = []

    def _send_packet(payload: bytes) -> None:
        with io_lock:
            sock.sendall(ui_frame(1, payload))

    rpc_client = PwRpcClient(PwCallbackClientImpl(), [PwRpcChannel(1, _send_packet)], _GATEWAY_METRIC_SERVICES)

    def _reader() -> None:
        while not stop_event.is_set():
            with io_lock:
                try:
                    chunk = sock.recv(4096)
                except (TimeoutError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    continue
                except OSError as exc:
                    if not stop_event.is_set():
                        errors.append(exc)
                    return
            if not chunk:
                return
            for frame in decoder.process(chunk):
                if frame.ok() and frame.address == 1:
                    rpc_client.process_packet(frame.data)

    reader_thread = threading.Thread(target=_reader, name="gateway-metric-reader", daemon=True)
    reader_thread.start()
    try:
        metrics = collect_metrics_tree(cast(Any, rpc_client.channel(1)).rpcs, detokenizer, timeout_s=timeout_s)
        if errors:
            raise RuntimeError(f"Gateway MetricService transport error: {errors[0]}")
        return metrics
    finally:
        stop_event.set()
        reader_thread.join(timeout=2.0)
        with io_lock:
            sock.close()


def _resolve_gateway_tls_material(
    cafile: Path | None, certfile: Path | None, keyfile: Path | None
) -> tuple[Path, Path, Path]:
    resolved = tuple(
        path or (Path(v) if (v := os.environ.get(env)) else None)
        for path, env in (
            (cafile, "MCUBRIDGE_CA_CERT"),
            (certfile, "MCUBRIDGE_CLIENT_CERT"),
            (keyfile, "MCUBRIDGE_CLIENT_KEY"),
        )
    )
    if any(p is None for p in resolved):
        raise typer.BadParameter(
            "--gateway-metrics requires --cafile, --certfile, and --keyfile "
            "(or MCUBRIDGE_CA_CERT, MCUBRIDGE_CLIENT_CERT, MCUBRIDGE_CLIENT_KEY)"
        )
    return cast(tuple[Path, Path, Path], resolved)


def run_gateway_metrics_poll(
    *,
    host: str,
    port: int,
    cafile: Path,
    certfile: Path,
    keyfile: Path,
    token_database: Path | None = None,
    timeout_s: float = DEFAULT_METRICS_TIMEOUT_S,
    watch_interval: float | None = None,
    count: int = 1,
) -> int:
    """Query and print detokenized gateway ``pw_metric`` JSON snapshots (one-shot or polling)."""
    samples = 0
    while True:
        metrics = fetch_gateway_metrics(
            host,
            port,
            cafile=cafile,
            certfile=certfile,
            keyfile=keyfile,
            token_database=token_database,
            timeout_s=timeout_s,
        )
        typer.echo(json.dumps(metrics, indent=2, sort_keys=True))
        samples += 1
        if watch_interval is None or (count > 0 and samples >= count):
            return samples
        time.sleep(watch_interval)


def _parse_socket_host_port(socket_url: str) -> tuple[str, int]:
    parsed = urlparse(socket_url)
    if not parsed.hostname or parsed.port is None:
        raise ValueError(f"Invalid socket endpoint URL (expected socket://host:port): {socket_url}")
    return parsed.hostname, parsed.port


def open_bridge_transport(
    device: str, *, baudrate: int = protocol.DEFAULT_BAUDRATE, socket_timeout_s: float = DEFAULT_SOCKET_TIMEOUT_S
) -> BridgeTransport:
    """Open either a serial/PTY device or a TCP socket endpoint for HDLC traffic."""
    resolved_url = resolve_console_endpoint(device)
    if not resolved_url:
        raise ValueError("Device or socket endpoint must not be empty")
    if resolved_url.startswith("socket://"):
        sock = socket.create_connection(_parse_socket_host_port(resolved_url), timeout=socket_timeout_s)
        sock.settimeout(None)
        return BridgeTransport(
            endpoint=device,
            resolved_url=resolved_url,
            reader=pw_hdlc.rpc.SocketReader(sock, DEFAULT_READ_SIZE),
            writer=sock.sendall,
            closer=sock.close,
            read_chunk=lambda size: sock.recv(size) if select.select([sock], [], [], 0.1)[0] else b"",
            flush=lambda: None,
        )
    ser = serial.serial_for_url(
        resolved_url, baudrate=baudrate, timeout=0.1, write_timeout=2.0, xonxoff=False, rtscts=False, dsrdtr=False
    )
    return BridgeTransport(
        endpoint=device,
        resolved_url=resolved_url,
        reader=pw_hdlc.rpc.SerialReader(cast(Any, ser), DEFAULT_READ_SIZE),
        writer=ser.write,
        closer=ser.close,
        read_chunk=ser.read,
        flush=ser.flush,
    )


def resolve_link_secret(*, insecure: bool = False) -> bytes:
    """Resolve the authenticated-link secret from the environment or OpenWrt UCI."""
    if insecure:
        return b""
    if env_secret := os.environ.get("MCUBRIDGE_SERIAL_SHARED_SECRET"):
        return env_secret.encode("utf-8")
    config = load_runtime_config()
    if get_config_source() == "uci" and config.serial_shared_secret:
        return config.serial_shared_secret
    raise ValueError(
        "No serial shared secret is available. Configure OpenWrt UCI, set "
        "MCUBRIDGE_SERIAL_SHARED_SECRET, or explicitly use --insecure for an isolated test link."
    )


def establish_link_security(
    transport: BridgeTransport,
    shared_secret: bytes,
    *,
    response_timeout_s: float = 5.0,
    reset_settle_s: float = 0.15,
) -> tuple[LinkCipher | None, bytes]:
    """Run LinkReset/LinkSync v2 before exposing RPC; reuse daemon HMAC and AEAD implementations."""
    host_nonce = secrets.token_bytes(protocol.HANDSHAKE_NONCE_LENGTH)

    def _send_plain(rpc_ids: tuple[int, int], call_id: int, payload: Any) -> None:
        pkt = pw_packets.encode_request(RpcIds(protocol.HDLC_ADDRESS_RPC, rpc_ids[0], rpc_ids[1], call_id), payload)
        transport.writer(ui_frame(protocol.HDLC_ADDRESS_RPC, pkt))
        transport.flush()

    _send_plain(_LINK_RESET_IDS, 1, mcu_wire_pb2.SubscribeRequest())
    if reset_settle_s > 0:
        time.sleep(reset_settle_s)
    host_tag = SerialHandshakeManager.calculate_handshake_tag(shared_secret, host_nonce)
    _send_plain(_LINK_SYNC_IDS, 2, mcu_wire_pb2.LinkSync(nonce=host_nonce, tag=host_tag))

    decoder, deadline = FrameDecoder(), time.monotonic() + response_timeout_s
    while time.monotonic() < deadline:
        chunk = transport.read_chunk(DEFAULT_READ_SIZE)
        if not chunk:
            continue
        for byte_index, value in enumerate(chunk):
            for frame in decoder.process(bytes((value,))):
                if not frame.ok() or frame.address != protocol.HDLC_ADDRESS_RPC:
                    continue
                try:
                    packet = pw_packets.decode(frame.data)
                except (ProtobufDecodeError, ValueError, TypeError):
                    continue
                if _require_rpc_ids(packet.service_id, packet.method_id) != _LINK_SYNC_IDS or packet.call_id != 2:
                    continue
                if packet.type != PacketType.RESPONSE or packet.status != 0:
                    raise ConnectionError(f"MCU rejected LinkSync (packet_type={packet.type}, status={packet.status})")
                response = mcu_wire_pb2.LinkSync.FromString(packet.payload)
                if not hmac.compare_digest(response.nonce, host_nonce):
                    raise ConnectionError("MCU LinkSync response nonce does not match the outstanding request")
                if shared_secret and len(response.mcu_nonce) != protocol.HANDSHAKE_NONCE_LENGTH:
                    raise ConnectionError("MCU LinkSync response omitted its required v2 nonce")
                expected_tag = SerialHandshakeManager.calculate_handshake_response_tag(
                    shared_secret, host_nonce, response.mcu_nonce
                )
                if not hmac.compare_digest(response.tag, expected_tag):
                    raise ConnectionError("MCU LinkSync response authentication failed")
                cipher = LinkCipher.for_host(shared_secret, host_nonce, response.mcu_nonce) if shared_secret else None
                next_offset = byte_index + 1
                return cipher, chunk[next_offset:]
    raise TimeoutError(f"Timed out waiting {response_timeout_s:.1f}s for authenticated MCU LinkSync v2 response")


class SecureHdlcReader(CancellableReader):
    """Decrypt complete MCU HDLC frames before passing them to upstream HdlcRpcClient."""

    def __init__(self, reader: CancellableReader, cipher: LinkCipher | None, *, initial_bytes: bytes = b"") -> None:
        cast(Any, super()).__init__(reader)
        self._reader, self._cipher = reader, cipher
        self._decoder, self._ready, self._initial_bytes = FrameDecoder(), deque[bytes](), initial_bytes

    def read(self) -> bytes:
        while not self._ready:
            raw = self._initial_bytes or self._reader.read()
            self._initial_bytes = b""
            if not raw:
                return b""
            for frame in self._decoder.process(raw):
                if not frame.ok():
                    _HOST_LOGGER.warning("Dropping invalid HDLC frame in secure console reader")
                    continue
                payload = frame.data
                if self._cipher is not None:
                    try:
                        payload = self._cipher.decrypt(frame.address, payload)
                    except ValueError as exc:
                        _HOST_LOGGER.error(
                            "Rejected unauthenticated or replayed MCU frame",
                            extra={"address": frame.address, "error": str(exc)},
                        )
                        continue
                self._ready.append(ui_frame(frame.address, payload))
        return self._ready.popleft()

    def cancel_read(self) -> None:
        self._reader.cancel_read()


class SecureHdlcWriter:
    """Encrypt host HDLC frames with the active session cipher before physical TX."""

    def __init__(self, transport: BridgeTransport, cipher: LinkCipher | None) -> None:
        self._transport, self._cipher = transport, cipher
        self._protected_control_ids = (_LINK_RESET_IDS, _LINK_SYNC_IDS)

    def __call__(self, encoded_frame: bytes) -> None:
        valid_frames = [f for f in FrameDecoder().process(encoded_frame) if f.ok()]
        if len(valid_frames) != 1:
            raise ValueError("Pigweed console writer expected exactly one complete HDLC frame")
        frame = valid_frames[0]
        if frame.address == protocol.HDLC_ADDRESS_RPC:
            try:
                packet = pw_packets.decode(frame.data)
            except (ProtobufDecodeError, ValueError, TypeError) as exc:
                raise ValueError("Pigweed console produced a malformed RPC packet") from exc
            if (
                packet.type == PacketType.REQUEST
                and _require_rpc_ids(packet.service_id, packet.method_id) in self._protected_control_ids
            ):
                raise ValueError(
                    "LinkReset/LinkSync cannot be issued from the REPL; restart the console to re-handshake"
                )
        payload = self._cipher.encrypt(frame.address, frame.data) if self._cipher is not None else frame.data
        self._transport.writer(ui_frame(frame.address, payload))
        self._transport.flush()


def create_secure_rpc_io(
    transport: BridgeTransport, *, shared_secret: bytes, reset_settle_s: float = 0.15, response_timeout_s: float = 5.0
) -> tuple[SecureHdlcReader, SecureHdlcWriter, bool]:
    """Authenticate the physical link and create the encrypted Pigweed stream adapters."""
    cipher, pending = establish_link_security(
        transport, shared_secret, reset_settle_s=reset_settle_s, response_timeout_s=response_timeout_s
    )
    return (
        SecureHdlcReader(transport.reader, cipher, initial_bytes=pending),
        SecureHdlcWriter(transport, cipher),
        cipher is not None,
    )


def create_rpc_client(
    reader: CancellableReader,
    writer: Callable[[bytes], Any],
    *,
    detokenizer: detokenize.Detokenizer,
    mcu_logger: logging.Logger,
    console_logger: logging.Logger,
    protos: Sequence[ModuleType] | None = None,
    channel_id: int = DEFAULT_CHANNEL_ID,
) -> pw_hdlc.rpc.HdlcRpcClient:
    """Construct an upstream Pigweed ``HdlcRpcClient`` wired to MCU Bridge HDLC addresses."""
    return pw_hdlc.rpc.HdlcRpcClient(
        reader=reader,
        paths_or_modules=list(protos) if protos is not None else load_rpc_protos(),
        channels=[PwRpcChannel(channel_id, pw_hdlc.rpc.channel_output(writer, address=protocol.HDLC_ADDRESS_RPC))],
        output=make_log_frame_handler(detokenizer, mcu_logger),
        rpc_frames_address=protocol.HDLC_ADDRESS_RPC,
        log_frames_address=protocol.HDLC_ADDRESS_LOG,
        extra_frame_handlers={protocol.HDLC_ADDRESS_CONSOLE: make_console_frame_handler(console_logger)},
    )


def build_console_embed(
    device: pw_hdlc.rpc.HdlcRpcClient,
    detokenizer: detokenize.Detokenizer,
    *,
    mcu_logger: logging.Logger | None = None,
    console_logger: logging.Logger | None = None,
    host_logger: logging.Logger | None = None,
    endpoint_label: str = "",
    token_db_path: Path | None = None,
    config_file_path: Path | None = None,
    channel_id: int = DEFAULT_CHANNEL_ID,
    metrics_timeout_s: float = DEFAULT_METRICS_TIMEOUT_S,
) -> PwConsoleEmbed:
    """Configure an upstream ``pw_console.PwConsoleEmbed`` with REPL helpers and log panes."""
    mcu_log = mcu_logger or logging.getLogger(MCU_LOG_LOGGER_NAME)
    console_log = console_logger or logging.getLogger(MCU_CONSOLE_LOGGER_NAME)
    host_log = host_logger or logging.getLogger(HOST_LOG_LOGGER_NAME)
    rpcs = device.rpcs(channel_id)
    title = f"{APP_TITLE} ({endpoint_label})" if endpoint_label else APP_TITLE
    db_line = str(token_db_path) if token_db_path is not None else "none (raw UTF-8 fallback)"
    embed = PwConsoleEmbed(
        global_vars={
            "device": device,
            "rpcs": rpcs,
            "protos": cast(Any, device.protos).packages,
            "detokenizer": detokenizer,
            "get_metrics": lambda timeout_s=metrics_timeout_s: collect_metrics_tree(
                rpcs, detokenizer, timeout_s=timeout_s
            ),
            "logs": mcu_log,
            "console_logs": console_log,
            "host_logs": host_log,
        },
        local_vars=None,
        loggers={
            "MCU Logs": [mcu_log],
            "MCU Console": [console_log],
            "Host Logs": [host_log, logging.getLogger("pw_rpc"), logging.getLogger("pw_hdlc")],
        },
        repl_startup_message=(
            f"{title}\nToken database: {db_line}\n\nREPL examples:\n"
            "  rpcs.rpc.pb.SystemService.GetVersion()\n"
            "  rpcs.rpc.pb.SystemService.GetCapabilities()\n"
            "  rpcs.rpc.pb.GpioService.DigitalRead(pin=13)\n"
            "  get_metrics()\n"
        ),
        help_text=__doc__,
        app_title=title,
        config_file_path=config_file_path,
    )
    completions = flattened_rpc_completions([ClientInfo("rpcs", rpcs, device.client)])
    completions.update(
        {
            "get_metrics()": "Fetch detokenized pw_metric tree via MetricService.Get",
            "device": "HdlcRpcClient connected to the MCU bridge",
            "detokenizer": "Pigweed Detokenizer instance",
            "logs": "Python logger bound to the MCU Logs pane",
        }
    )
    embed.add_sentence_completer(completions)
    return embed


def build_check_summary(
    *,
    device: str,
    baudrate: int,
    token_database: Path | None,
    firmware: Path | None,
    channel_id: int,
    insecure: bool = False,
) -> dict[str, Any]:
    """Resolve configuration, tokenizer, protos, and link-security mode without opening hardware."""
    detokenizer, loaded_db = build_detokenizer(token_database, firmware=firmware)
    shared_secret = resolve_link_secret(insecure=insecure)
    return {
        "link_security": "authenticated ChaCha20-Poly1305" if shared_secret else "unauthenticated (explicit opt-in)",
        "app_title": APP_TITLE,
        "device": device,
        "resolved_url": resolve_console_endpoint(device),
        "baudrate": baudrate,
        "channel_id": channel_id,
        "hdlc_addresses": {
            "rpc": protocol.HDLC_ADDRESS_RPC,
            "log": protocol.HDLC_ADDRESS_LOG,
            "console": protocol.HDLC_ADDRESS_CONSOLE,
        },
        "token_database": str(loaded_db) if loaded_db is not None else None,
        "token_entries": len(detokenizer.database),
        "services": list_rpc_service_names(load_rpc_protos()),
    }


cli = typer.Typer(
    description="Interactive Pigweed console (pw_console, pw_rpc, pw_tokenizer, pw_metric) for Arduino MCU Bridge 2.",
    add_completion=False,
)


@cli.command()
def run_console(
    device: Annotated[
        str,
        typer.Option(
            "--device",
            "-d",
            envvar="MCUBRIDGE_SERIAL_PORT",
            description="Serial port, PTY path (/dev/pts/N), or TCP socket URL (tcp://host:port, socket://host:port).",
        ),
    ] = DEFAULT_DEVICE,
    baudrate: Annotated[
        int, typer.Option("--baudrate", "-b", description="UART baud rate for serial/PTY links.")
    ] = protocol.DEFAULT_BAUDRATE,
    token_database: Annotated[
        Path | None,
        typer.Option(
            "--token-database",
            "-t",
            description="Path to Pigweed token database (.csv, .bin, or firmware .elf).",
        ),
    ] = None,
    firmware: Annotated[
        Path | None,
        typer.Option(
            "--firmware",
            "-f",
            description="Optional firmware binary path used to auto-locate sibling tokens.csv or ELF database.",
        ),
    ] = None,
    config_file: Annotated[
        Path | None, typer.Option("--config-file", description="Optional pw_console YAML configuration file.")
    ] = None,
    channel_id: Annotated[
        int,
        typer.Option("--channel-id", description="Pigweed RPC channel ID."),
    ] = DEFAULT_CHANNEL_ID,
    metrics_timeout: Annotated[
        float, typer.Option("--metrics-timeout", description="Timeout in seconds for get_metrics() RPC calls.")
    ] = DEFAULT_METRICS_TIMEOUT_S,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            description="Validate protos, endpoint URL, tokenizer, and link security without opening a TTY.",
        ),
    ] = False,
    insecure: Annotated[
        bool,
        typer.Option(
            "--insecure",
            description="Explicitly use an unauthenticated link. Only for isolated development/testing links.",
        ),
    ] = False,
    gateway_metrics: Annotated[
        bool,
        typer.Option(
            "--gateway-metrics",
            description="Query live pw.metric.proto.MetricService/Get counters from mcubridge-gateway-cpp over mTLS.",
        ),
    ] = False,
    gateway_host: Annotated[
        str, typer.Option("--gateway-host", description="Gateway hostname for --gateway-metrics.")
    ] = "127.0.0.1",
    gateway_port: Annotated[
        int, typer.Option("--gateway-port", description="Gateway mTLS port for --gateway-metrics.")
    ] = protocol.DEFAULT_CLOUD_PORT,
    cafile: Annotated[
        Path | None,
        typer.Option("--cafile", description="CA certificate PEM for --gateway-metrics (env: MCUBRIDGE_CA_CERT)."),
    ] = None,
    certfile: Annotated[
        Path | None,
        typer.Option(
            "--certfile",
            description="Client certificate PEM for --gateway-metrics (env: MCUBRIDGE_CLIENT_CERT).",
        ),
    ] = None,
    keyfile: Annotated[
        Path | None,
        typer.Option(
            "--keyfile",
            description="Client private key PEM for --gateway-metrics (env: MCUBRIDGE_CLIENT_KEY).",
        ),
    ] = None,
    watch: Annotated[
        float | None,
        typer.Option("--watch", description="Polling interval in seconds for continuous --gateway-metrics collection."),
    ] = None,
    count: Annotated[
        int,
        typer.Option(
            "--count",
            description="Number of --gateway-metrics samples to collect with --watch (0=infinite).",
        ),
    ] = 1,
) -> None:
    """Launch the interactive Pigweed bridge console or validate its configuration."""
    if gateway_metrics:
        if watch is not None and watch <= 0:
            raise typer.BadParameter("--watch must be greater than zero")
        if count < 0:
            raise typer.BadParameter("--count must be non-negative")
        resolved_ca, resolved_cert, resolved_key = _resolve_gateway_tls_material(cafile, certfile, keyfile)
        run_gateway_metrics_poll(
            host=gateway_host,
            port=gateway_port,
            cafile=resolved_ca,
            certfile=resolved_cert,
            keyfile=resolved_key,
            token_database=token_database,
            timeout_s=metrics_timeout,
            watch_interval=watch,
            count=count,
        )
        return
    if check:
        typer.echo(
            json.dumps(
                build_check_summary(
                    device=device,
                    baudrate=baudrate,
                    token_database=token_database,
                    firmware=firmware,
                    channel_id=channel_id,
                    insecure=insecure,
                ),
                indent=2,
                sort_keys=True,
            )
        )
        return

    detokenizer, loaded_db = build_detokenizer(token_database, firmware=firmware)
    shared_secret = resolve_link_secret(insecure=insecure)
    mcu_log, console_log, host_log = (
        logging.getLogger(MCU_LOG_LOGGER_NAME),
        logging.getLogger(MCU_CONSOLE_LOGGER_NAME),
        logging.getLogger(HOST_LOG_LOGGER_NAME),
    )
    transport = open_bridge_transport(device, baudrate=baudrate)
    rpc_client: pw_hdlc.rpc.HdlcRpcClient | None = None
    try:
        secure_reader, secure_writer, authenticated = create_secure_rpc_io(transport, shared_secret=shared_secret)
        if authenticated:
            _HOST_LOGGER.info("MCU link authenticated; ChaCha20-Poly1305 protection enabled")
        else:
            _HOST_LOGGER.warning("MCU link is unauthenticated by explicit user request")
        rpc_client = create_rpc_client(
            secure_reader,
            secure_writer,
            detokenizer=detokenizer,
            mcu_logger=mcu_log,
            console_logger=console_log,
            channel_id=channel_id,
        )
        embed = build_console_embed(
            rpc_client,
            detokenizer,
            mcu_logger=mcu_log,
            console_logger=console_log,
            host_logger=host_log,
            endpoint_label=transport.resolved_url,
            token_db_path=loaded_db,
            config_file_path=config_file,
            channel_id=channel_id,
            metrics_timeout_s=metrics_timeout,
        )
        embed.setup_python_logging(loggers_with_no_propagation=[mcu_log, console_log])
        cast(Any, embed).embed()
    finally:
        if rpc_client is not None:
            rpc_client.close()
        transport.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point registered as the ``pw bridge-console`` plugin in ``pigweed.json``."""
    try:
        cli(args=list(argv) if argv is not None else None, prog_name="pw bridge-console", standalone_mode=True)
    except SystemExit as exc:
        return 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
