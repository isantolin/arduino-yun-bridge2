#!/usr/bin/env python3
"""[MIL-SPEC/SIL-2] Master Multi-Architecture Hardware Mesh Acceptance Runner (simavr + Renode + QEMU)."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import serial
import structlog
import tenacity
import typer
from google.protobuf.message import DecodeError, Message
from pw_emu.frontend import Emulator
from pw_hdlc.decode import FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_rpc import packets as pw_packets
from pw_rpc.descriptors import RpcIds
from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket

from mcubridge.config.logging import configure_logging
from mcubridge.protocol import protocol
from mcubridge.services.handshake import SerialHandshakeManager
from mcubridge_client import mcu_wire_pb2
from mcubridge_client.cli import bridge_session
from tools.arduino_core_metadata import ArduinoCoreMetadata, read_metadata_json, resolve_core_metadata
from tools.boards import BOARD_MEGA, BOARD_MKRWIFI1010, BOARD_NANO_ESP32, BoardSpec
from tools.ci.bazel_firmware import build_firmware_with_bazel
from tools.emulation.emulation_runner import (
    CLOUD_HOST,
    CLOUD_PORT,
    DEFAULT_SHARED_SECRET,
    EmulationState,
    audit_post_execution_status,
    ensure_cloud_gateway,
    resolve_firmware_token_database,
    setup_fake_uci,
    wait_for_daemon_sync,
)
from tools.emulation.process_utils import cleanup_paths, start_daemon_thread, stream_pump, terminate_process_tree
from tools.emulation.pw_emu_runner import audit_gateway_pw_metrics
from tools.emulation.qemu_runner import find_qemu_binary, start_qemu_emulator, stop_qemu_emulator
from tools.emulation.renode_runner import find_renode_binary, start_renode_emulator, stop_renode_emulator
from tools.emulation.simavr_runner import (
    build_simavr_runner,
    report_simavr_diagnostics,
    start_simavr_emulator,
    stop_simavr_emulator,
)

repo_root = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)

configure_logging(console=True)
logger = structlog.get_logger("fleet_mesh_hardware")

UART_READY_PROBE_INTERVAL_SECONDS = 0.5
EMULATOR_LIVENESS_POLL_SECONDS = 0.5
_FILE_UPLOAD_PROBE = b"MCUBRIDGE_UPLOAD_E6"


@dataclass
class NodeRuntime:
    name: str
    board: BoardSpec
    metadata: ArduinoCoreMetadata
    firmware_path: Path
    temp_dir: Path
    status_file: Path
    pty_path: str | None = None
    procs: list[subprocess.Popen[str]] = field(default_factory=list[subprocess.Popen[str]])


def resolve_node_metadata(board: BoardSpec, build_dir: Path) -> ArduinoCoreMetadata:
    """Resolve board metadata from build directory JSON or core definitions (Rule 15 / Rule 27)."""
    meta_json = build_dir / "arduino_core_metadata.json"
    return read_metadata_json(meta_json) if meta_json.exists() else resolve_core_metadata(board.fqbn)


def ensure_firmware_compiled(sketch_path: Path, fqbn: str, output_path: Path) -> Path:
    """Build firmware with Bazel if missing and stage the expected artifact."""
    if output_path.exists():
        return output_path
    logger.info("Building firmware with Bazel", fqbn=fqbn, sketch=sketch_path.name)
    artifacts = build_firmware_with_bazel(sketch_path, fqbn, output_path.parent, repo_root=repo_root)
    if artifacts is None or not output_path.exists():
        raise RuntimeError(f"Bazel firmware build failed or unavailable for {fqbn}")
    return output_path


def spawn_daemon_for_node(node: NodeRuntime, slave_name: str, log_collector: EmulationState) -> subprocess.Popen[str]:
    """Configure fake UCI and spawn an independent mcubridge daemon for a mesh node."""
    _, _, daemon_env = setup_fake_uci(
        slave_name,
        device_id=node.name,
        shared_secret=DEFAULT_SHARED_SECRET,
        base_dir=node.temp_dir,
        status_file=node.status_file,
        token_database=resolve_firmware_token_database(node.firmware_path),
        label=node.name,
    )
    logger.info("Spawning mcubridge daemon for node", node=node.name, pty=slave_name)
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "mcubridge.daemon"],
        env=daemon_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    start_daemon_thread(stream_pump, f"daemon-{node.name}", proc.stdout, log_collector.on_line, f"daemon-{node.name}")
    node.procs.append(proc)
    return proc


def wait_for_firmware_uart_ready(port: str, timeout: float) -> bool:
    """Wait for one authenticated LinkSync response without queuing overlapping probes."""
    sync_op = protocol.get_operation("rpc.pb.SystemService/LinkSync")
    reset_op = protocol.get_operation("rpc.pb.SystemService/LinkReset")
    if (
        sync_op is None
        or sync_op.service_id is None
        or sync_op.method_id is None
        or reset_op is None
        or reset_op.service_id is None
        or reset_op.method_id is None
    ):
        raise RuntimeError("LinkSync is missing generated RPC metadata")
    if timeout <= 0:
        return False

    ser = serial.serial_for_url(
        port,
        baudrate=protocol.DEFAULT_SAFE_BAUDRATE,
        timeout=min(0.1, timeout),
        write_timeout=min(1.0, timeout),
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
        do_not_open=True,
    )
    decoder, secret = FrameDecoder(), DEFAULT_SHARED_SECRET.encode("utf-8")
    pending_sync: tuple[int, bytes] | None = None
    call_id, next_probe, deadline = 0, 0.0, time.monotonic() + timeout
    rx_bytes = decoded_frames = invalid_frames = rpc_responses = 0
    first_rx = bytearray()

    def _send_rpc(service_id: int, method_id: int, msg: Message, err_msg: str) -> int:
        nonlocal call_id
        call_id = (call_id + 1) & protocol.UINT16_MAX or 1
        frame = ui_frame(
            protocol.HDLC_ADDRESS_RPC,
            pw_packets.encode_request(RpcIds(protocol.HDLC_ADDRESS_RPC, service_id, method_id, call_id), msg),
        )
        if ser.write(frame) != len(frame):
            raise OSError(err_msg)
        return call_id

    try:
        ser.dtr = False
        ser.open()
        while time.monotonic() < deadline:
            if pending_sync is None and time.monotonic() >= next_probe:
                _send_rpc(
                    reset_op.service_id,
                    reset_op.method_id,
                    mcu_wire_pb2.SubscribeRequest(),
                    "Partial write while resetting MCU link readiness probe",
                )
                nonce = secrets.token_bytes(protocol.HANDSHAKE_NONCE_LENGTH)
                tag = SerialHandshakeManager.calculate_handshake_tag(secret, nonce)
                sync_cid = _send_rpc(
                    sync_op.service_id,
                    sync_op.method_id,
                    mcu_wire_pb2.LinkSync(nonce=nonce, tag=tag),
                    "Partial write while probing MCU UART readiness",
                )
                pending_sync = (sync_cid, nonce)

            if received := ser.read(512):
                rx_bytes += len(received)
                if len(first_rx) < 64:
                    first_rx.extend(received[: 64 - len(first_rx)])
            frames = list(decoder.process(received))
            decoded_frames += len(frames)
            for frame in frames:
                if not frame.ok():
                    invalid_frames += 1
                    continue
                if frame.address != protocol.HDLC_ADDRESS_RPC:
                    continue
                response = RpcPacket()
                try:
                    response.ParseFromString(frame.data)
                except DecodeError:
                    continue
                if response.type == PacketType.RESPONSE:
                    rpc_responses += 1
                if pending_sync is None or response.call_id != pending_sync[0] or response.type != PacketType.RESPONSE:
                    continue
                expected_nonce = pending_sync[1]
                pending_sync = None
                next_probe = time.monotonic() + UART_READY_PROBE_INTERVAL_SECONDS
                if (
                    response.status != 0
                    or response.service_id != sync_op.service_id
                    or response.method_id != sync_op.method_id
                ):
                    continue
                try:
                    sync_resp = mcu_wire_pb2.LinkSync.FromString(response.payload)
                    expected_tag = SerialHandshakeManager.calculate_handshake_response_tag(
                        secret, expected_nonce, sync_resp.mcu_nonce
                    )
                except (DecodeError, ValueError):
                    continue
                if sync_resp.nonce == expected_nonce and hmac.compare_digest(sync_resp.tag, expected_tag):
                    logger.info("Firmware UART authenticated after POST", port=port)
                    return True
    finally:
        ser.close()

    logger.error(
        "Firmware UART did not complete authenticated LinkSync",
        port=port,
        rx_bytes=rx_bytes,
        decoded_frames=decoded_frames,
        invalid_frames=invalid_frames,
        rpc_responses=rpc_responses,
        first_rx_hex=first_rx.hex(),
        pending_call_id=pending_sync[0] if pending_sync is not None else None,
    )
    return False


def wait_for_node_ready(status_file: Path, timeout: float = 30.0) -> bool:
    """Wait for node to complete both cryptographic synchronization and capabilities discovery."""
    return wait_for_daemon_sync(status_file, timeout=timeout, require_capabilities=True)


def emulator_exit_reason(name: str, handle: Emulator) -> str | None:
    """Return a failure reason if a pw_emu Emulator has exited."""
    return None if handle.running() else f"emulator {name} exited during verification"


async def verify_with_emulator_watchdog(nodes: tuple[NodeRuntime, ...], emulators: dict[str, Emulator]) -> str | None:
    """Run mesh verification, aborting as soon as any emulator process exits."""
    verification = asyncio.create_task(verify_mesh_interoperability(nodes))
    while not verification.done():
        if (reason := next((r for n, h in emulators.items() if (r := emulator_exit_reason(n, h))), None)) is not None:
            verification.cancel()
            await asyncio.gather(verification, return_exceptions=True)
            return reason
        await asyncio.wait({verification}, timeout=EMULATOR_LIVENESS_POLL_SECONDS)
    return None if verification.result() else "cross-node mesh verification failed"


async def get_node_version_with_reconnect(node: NodeRuntime) -> mcu_wire_pb2.VersionResponse | None:
    """Probe GetVersion over a fresh Gateway session for each attempt."""
    try:
        async for attempt in tenacity.AsyncRetrying(
            stop=tenacity.stop_after_attempt(5),
            wait=tenacity.wait_fixed(1.0),
            retry=tenacity.retry_if_exception_type((RuntimeError, OSError, tenacity.TryAgain)),
            reraise=True,
        ):
            with attempt:
                async with bridge_session(host=CLOUD_HOST, port=CLOUD_PORT, device_id=node.name, timeout_ms=10000) as (
                    _channel,
                    stub,
                ):
                    response = await stub.GetVersion(mcu_wire_pb2.SubscribeRequest())
                if response.major == 2 and response.minor == 8:
                    logger.info(
                        "Node GetVersion verified",
                        node=node.name,
                        version=f"{response.major}.{response.minor}.{response.patch}",
                        attempt=attempt.retry_state.attempt_number - 1,
                    )
                    return response
                logger.warning(
                    "GetVersion returned an unexpected version; reconnecting...",
                    node=node.name,
                    attempt=attempt.retry_state.attempt_number - 1,
                    major=response.major,
                    minor=response.minor,
                )
                raise tenacity.TryAgain
    except (RuntimeError, OSError, tenacity.TryAgain) as exc:
        logger.error(
            "GetVersion failed after reconnect attempts",
            node=node.name,
            error=str(exc),
            error_type=type(exc).__name__,
        )
    return None


async def _retry_node_rpc[T](
    node_name: str,
    label: str,
    action: Callable[[], Awaitable[T]],
    *,
    validate: Callable[[T], bool] | None = None,
    attempts: int = 5,
    delay_seconds: float = 1.5,
) -> T | None:
    """Retry a node RPC probe up to `attempts` times on transient transport errors or invalid results."""
    last_error: str | None = None
    try:
        async for attempt in tenacity.AsyncRetrying(
            stop=tenacity.stop_after_attempt(attempts),
            wait=tenacity.wait_fixed(delay_seconds),
            retry=tenacity.retry_if_exception_type(
                (RuntimeError, TimeoutError, ConnectionError, OSError, tenacity.TryAgain)
            ),
            reraise=True,
        ):
            with attempt:
                try:
                    result = await action()
                except (RuntimeError, TimeoutError, ConnectionError, OSError) as exc:
                    last_error = str(exc)
                    logger.warning(
                        f"{label} attempt failed, retrying...",
                        node=node_name,
                        attempt=attempt.retry_state.attempt_number - 1,
                        error=last_error,
                    )
                    raise
                if validate is None or validate(result):
                    return result
                logger.warning(
                    f"{label} returned invalid result, retrying...",
                    node=node_name,
                    attempt=attempt.retry_state.attempt_number - 1,
                )
                raise tenacity.TryAgain
    except (RuntimeError, TimeoutError, ConnectionError, OSError, tenacity.TryAgain):
        logger.error(f"{label} failed", node=node_name, error=last_error)
    return None


async def verify_mesh_interoperability(nodes: tuple[NodeRuntime, ...]) -> bool:
    """Verify that all nodes are independently reachable, responsive to RPCs, and communicating."""
    logger.info("Executing cross-node RPC and mesh verification across all nodes simultaneously...")
    for node in nodes:
        logger.info("Verifying RPC services for node", node=node.name, board=node.board.label)
        if await get_node_version_with_reconnect(node) is None:
            return False
        async with bridge_session(host=CLOUD_HOST, port=CLOUD_PORT, device_id=node.name, timeout_ms=60000) as (
            _channel,
            stub,
        ):
            mem_resp = await _retry_node_rpc(
                node.name,
                "GetFreeMemory",
                lambda: stub.GetFreeMemory(mcu_wire_pb2.SubscribeRequest()),
                validate=lambda r: int(r.value) > 0,
            )
            if mem_resp is None:
                return False
            logger.info("Node GetFreeMemory verified", node=node.name, free_bytes=mem_resp.value)

            led_pin = node.metadata.led_builtin

            async def _toggle_led(pin: int = led_pin) -> bool:
                await stub.DigitalWrite(mcu_wire_pb2.DigitalWrite(pin=pin, value=1))
                await stub.DigitalWrite(mcu_wire_pb2.DigitalWrite(pin=pin, value=0))
                return True

            if await _retry_node_rpc(node.name, "DigitalWrite", _toggle_led) is None:
                return False
            logger.info("Node hardware actuation (LED) verified", node=node.name, pin=led_pin)

            if (
                await _retry_node_rpc(
                    node.name, "MailboxPush", lambda: stub.MailboxPush(mcu_wire_pb2.MailboxPush(data=b"PING"))
                )
                is None
            ):
                return False
            logger.info("Node MailboxPush verified", node=node.name)

            if not await verify_file_upload(node):
                return False
    return True


async def verify_file_upload(node: NodeRuntime) -> bool:
    """Verify the sketch-driven MCU pw_transfer upload reached the MPU filesystem."""
    uploaded_path = node.temp_dir / "fs" / "fleet_upload_probe.bin"
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        try:
            content = uploaded_path.read_bytes()
        except OSError:
            await asyncio.sleep(0.1)
            continue
        if content == _FILE_UPLOAD_PROBE:
            logger.info(
                "Node MCU-to-Linux file upload verified", node=node.name, path=str(uploaded_path), size=len(content)
            )
            return True
        logger.error(
            "MCU-to-Linux upload content mismatch",
            node=node.name,
            path=str(uploaded_path),
            expected=len(_FILE_UPLOAD_PROBE),
            received=len(content),
        )
        return False
    logger.error(
        "MCU-to-Linux upload did not reach the MPU filesystem before timeout",
        node=node.name,
        path=str(uploaded_path),
        timeout_seconds=20,
    )
    return False


def compile_fleet_firmwares() -> (
    tuple[tuple[Path, ArduinoCoreMetadata], tuple[Path, ArduinoCoreMetadata], tuple[Path, ArduinoCoreMetadata]]
):
    """Compile universal firmwares and extract metadata for all 3 targets."""
    sketch_path = repo_root / "mcubridge-library-arduino" / "examples" / "MeshFullServices" / "MeshFullServices.ino"

    def _compile(board: BoardSpec, artifact_name: str) -> tuple[Path, ArduinoCoreMetadata]:
        fw = ensure_firmware_compiled(
            sketch_path, board.fqbn, repo_root / "build" / str(board.emulator) / board.slug / artifact_name
        )
        return fw, resolve_node_metadata(board, fw.parent)

    return (
        _compile(BOARD_MEGA, "firmware.elf"),
        _compile(BOARD_MKRWIFI1010, "firmware.elf"),
        _compile(BOARD_NANO_ESP32, "firmware_flash.bin"),
    )


def _init_node_runtime(
    name: str, board: BoardSpec, metadata: ArduinoCoreMetadata, firmware_path: Path, base_temp_dir: Path
) -> tuple[NodeRuntime, Path]:
    """Create a node temp workspace and return (NodeRuntime, pw_emu_wdir)."""
    temp_dir = base_temp_dir / board.slug
    temp_dir.mkdir(parents=True, exist_ok=True)
    node = NodeRuntime(
        name=name,
        board=board,
        metadata=metadata,
        firmware_path=firmware_path,
        temp_dir=temp_dir,
        status_file=base_temp_dir / f"status_{board.slug}.json",
    )
    return node, temp_dir / "pw_emu"


def verify_host_binaries() -> tuple[Path, str, str] | None:
    """Locate and verify all host emulation binaries (simavr_pty_runner, renode, qemu)."""
    if not (runner_bin := build_simavr_runner()):
        logger.error("pw_emu_avr simavr_pty_runner could not be built on host system")
        return None
    if not (renode_bin := find_renode_binary()):
        logger.error("Renode binary not available on host system")
        return None
    if not (qemu_bin := find_qemu_binary()):
        logger.error("Espressif QEMU binary (esp32s3) not available on host system")
        return None
    return runner_bin, renode_bin, qemu_bin


def run_fleet_mesh_hardware_e2e(timeout_seconds: float = 180.0) -> bool:
    """Execute all 3 hardware emulators concurrently via Pigweed pw_emu and verify mesh operations."""
    logger.info("Starting Master Fleet Mesh Hardware Emulation (pw_emu: simavr + Renode + QEMU)")
    (fw_mega, meta_mega), (fw_mkr, meta_mkr), (fw_esp32, meta_esp32) = compile_fleet_firmwares()
    if verify_host_binaries() is None:
        return False

    base_temp_dir = Path(tempfile.mkdtemp(prefix="fleet_mesh_hw_"))
    log_collector = EmulationState()
    all_procs: list[subprocess.Popen[str]] = []
    simavr_emu: Emulator | None = None
    renode_emu: Emulator | None = None
    qemu_emu: Emulator | None = None
    simavr_wdir: Path | None = None
    node_mega = node_mkr = node_esp32 = None

    try:
        if gw_proc := ensure_cloud_gateway(log_collector):
            all_procs.append(gw_proc)

        node_mega, simavr_wdir = _init_node_runtime("mega-01", BOARD_MEGA, meta_mega, fw_mega, base_temp_dir)
        simavr_emu, node_mega.pty_path = start_simavr_emulator(
            simavr_wdir, node_mega.firmware_path, node_mega.metadata.mcu, node_mega.metadata.frequency_hz, "0"
        )
        node_mkr, renode_wdir = _init_node_runtime("mkr-02", BOARD_MKRWIFI1010, meta_mkr, fw_mkr, base_temp_dir)
        logger.info("Starting Renode via pw_emu for Node 2 (MKR WiFi 1010)")
        renode_emu, node_mkr.pty_path = start_renode_emulator(renode_wdir, node_mkr.firmware_path)

        node_esp32, qemu_wdir = _init_node_runtime("esp32-03", BOARD_NANO_ESP32, meta_esp32, fw_esp32, base_temp_dir)
        logger.info("Starting QEMU via pw_emu for Node 3 (Nano ESP32)")
        qemu_emu, node_esp32.pty_path = start_qemu_emulator(
            qemu_wdir, node_esp32.firmware_path, target=node_esp32.metadata.mcu
        )

        nodes = (node_mega, node_mkr, node_esp32)
        deadline = time.monotonic() + timeout_seconds
        logger.info("Waiting for all firmware POST checks to enable their UARTs...")
        for node in nodes:
            if node.pty_path is None:
                raise RuntimeError(f"No UART PTY configured for {node.name}")
            if (remaining := deadline - time.monotonic()) <= 0 or not wait_for_firmware_uart_ready(
                node.pty_path, timeout=remaining
            ):
                logger.error(
                    "Firmware UART did not complete authenticated LinkSync after POST",
                    node=node.name,
                    board=node.board.label,
                )
                return False
            logger.info("Firmware POST passed and UART is responsive", node=node.name, board=node.board.label)

        for node in nodes:
            if node.pty_path is None:
                raise RuntimeError(f"No UART PTY configured for {node.name}")
            all_procs.append(spawn_daemon_for_node(node, node.pty_path, log_collector))

        logger.info("Waiting for all 3 hardware emulators to complete cryptographic synchronization...")
        for node in nodes:
            if (remaining := deadline - time.monotonic()) <= 0:
                logger.error("Timed out waiting for all mesh nodes to synchronize")
                return False
            if not wait_for_node_ready(node.status_file, timeout=remaining):
                logger.error(
                    "Node failed cryptographic synchronization or capabilities discovery",
                    node=node.name,
                    board=node.board.label,
                )
                return False
            logger.info("Node synchronized successfully", node=node.name, board=node.board.label)

        emulators: dict[str, Emulator] = {"simavr": simavr_emu, "renode": renode_emu, "qemu": qemu_emu}
        if (failure := asyncio.run(verify_with_emulator_watchdog(nodes, emulators))) is not None:
            logger.error("Cross-node mesh verification failed", reason=failure)
            return False

        logger.info("Performing Rule 29 Post-Execution Status Audit on all 3 nodes...")
        for node in nodes:
            if not node.status_file.exists() or not audit_post_execution_status(node.status_file):
                logger.error("Rule 29 health audit failed for node", node=node.name)
                return False
            logger.info("Rule 29 status audit passed with 0 errors", node=node.name)

        if not audit_gateway_pw_metrics(min_device_sessions=len(nodes), min_dispatches=len(nodes)):
            logger.error("Pigweed MetricService gateway audit failed for fleet mesh")
            return False

        logger.info("✅ SUCCESS: All 3 hardware emulations executed and communicated simultaneously!")
        return True
    finally:
        logger.info("Tearing down all emulation subprocesses...")
        daemon_procs = [p for n in (node_mega, node_mkr, node_esp32) if n is not None for p in n.procs]
        terminate_process_tree(daemon_procs, timeout=3.0)
        stop_simavr_emulator(simavr_emu)
        stop_renode_emulator(renode_emu)
        stop_qemu_emulator(qemu_emu)
        terminate_process_tree([p for p in all_procs if p not in daemon_procs], timeout=3.0)
        if node_mega is not None and simavr_wdir is not None:
            report_simavr_diagnostics(node_mega.firmware_path, simavr_wdir)
        cleanup_paths(base_temp_dir)


cli = typer.Typer(
    description="Master Multi-Architecture Hardware Mesh Acceptance Runner (simavr + Renode + QEMU).",
    add_completion=False,
)


@cli.command()
def main(timeout: Annotated[float, typer.Option("--timeout", "-t", description="Timeout in seconds")] = 180.0) -> None:
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(repo_root)
    if not run_fleet_mesh_hardware_e2e(timeout_seconds=timeout):
        sys.exit(1)


if __name__ == "__main__":
    cli()
