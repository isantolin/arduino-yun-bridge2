#!/usr/bin/env python3
"""Physical Arduino Mega 2560 acceptance harness.

Unlike the Fleet Mesh harness, this runner talks to a real USB/UART serial
port. It compiles and (unless --no-upload is supplied) flashes the canonical
MeshFullServices sketch, then reuses the daemon/Gateway/Pigweed acceptance
checks from the emulation harness against the physical board.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Annotated

import structlog
import typer

from tools.arduino_core_metadata import ArduinoCoreMetadata, read_metadata_json
from tools.boards import BOARD_MEGA
from tools.emulation.emulation_runner import (
    CLOUD_PORT,
    EmulationState,
    audit_post_execution_status,
    cleanup_paths,
    ensure_cloud_gateway,
    terminate_process_tree,
    wait_for_tcp_ready,
)
from tools.emulation.test_fleet_mesh_hardware_e2e import (
    NodeRuntime,
    ensure_firmware_compiled,
    get_node_version_with_reconnect,
    spawn_daemon_for_node,
    verify_eeprom_interruption_recovery,
    wait_for_firmware_uart_ready,
    verify_mesh_interoperability,
    wait_for_node_ready,
)
from tools.emulation.pw_emu_runner import audit_gateway_pw_metrics

logger = structlog.get_logger("mega-physical-hardware")
repo_root = Path(__file__).resolve().parents[2]
DEFAULT_TIMEOUT_SECONDS = 240.0


def compile_and_upload(port: str, output_dir: Path, *, upload: bool) -> tuple[Path, ArduinoCoreMetadata]:
    """Build the same full-services firmware used by Fleet Mesh and optionally flash it."""
    sketch = repo_root / "mcubridge-library-arduino/examples/MeshFullServices/MeshFullServices.ino"
    firmware_output = output_dir / "firmware.elf"
    firmware_output.unlink(missing_ok=True)
    for stale_hex in output_dir.glob("*.hex"):
        stale_hex.unlink(missing_ok=True)
    firmware = ensure_firmware_compiled(sketch, BOARD_MEGA.fqbn, firmware_output)
    metadata = read_metadata_json(output_dir / "arduino_core_metadata.json")
    if upload:
        cli = shutil.which("arduino-cli")
        if cli is None:
            raise RuntimeError("arduino-cli is required to flash the physical Mega")
        hex_files = sorted(output_dir.glob("*.hex"))
        if not hex_files:
            raise RuntimeError(f"No Intel HEX image was produced in {output_dir}")
        logger.info("Flashing physical Arduino Mega 2560", port=port, image=str(hex_files[0]))
        subprocess.run(
            [cli, "upload", "--fqbn", BOARD_MEGA.fqbn, "--port", port, "--input-dir", str(output_dir)],
            check=True,
            timeout=180,
        )
        # Allow the bootloader and firmware POST to finish before probing UART.
        time.sleep(2.0)
    return firmware, metadata


def wait_for_log_marker(state: EmulationState, marker: str, timeout_seconds: float = 15.0) -> bool:
    """Wait for the MCU's tokenized pw_log marker to be detokenized by the daemon."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with state.lock:
            if any(marker in line for _, line in state.output_lines):
                return True
        time.sleep(0.1)
    return False


async def verify_physical_rpc_stress(node: NodeRuntime, iterations: int = 20) -> bool:
    """Exercise repeated authenticated RPC request/response cycles over the physical UART."""
    for iteration in range(iterations):
        if await get_node_version_with_reconnect(node) is None:
            logger.error("Physical Mega UART/RPC stress iteration failed", iteration=iteration + 1)
            return False
    logger.info("Physical Mega UART/RPC stress passed", iterations=iterations)
    return True


def run_physical_mega(port: str, *, timeout_seconds: float, upload: bool, allow_eeprom_overwrite: bool) -> bool:
    """Run authenticated serial, daemon, RPC, transfer, EEPROM and metric checks on a real Mega."""
    base_dir = Path(tempfile.mkdtemp(prefix="mcubridge_mega_physical_"))
    status_file = base_dir / "status.json"
    output_dir = repo_root / "build" / str(BOARD_MEGA.emulator) / BOARD_MEGA.slug
    output_dir.mkdir(parents=True, exist_ok=True)
    state = EmulationState()
    gateway_proc = None
    node: NodeRuntime | None = None
    success = False

    try:
        if not allow_eeprom_overwrite:
            raise RuntimeError(
                "EEPROM test overwrites the full 4,080-byte application resource; "
                "pass --allow-eeprom-overwrite to proceed"
            )
        if not Path(port).exists():
            raise RuntimeError(f"Serial port does not exist: {port}")

        firmware, metadata = compile_and_upload(port, output_dir, upload=upload)
        logger.info("Using physical Mega UART", port=port, baud=115200)

        gateway_proc = ensure_cloud_gateway(state)
        if gateway_proc is None and not wait_for_tcp_ready("127.0.0.1", CLOUD_PORT, timeout=1.0):
            raise RuntimeError("Pigweed Gateway is unavailable; build it or set MCUBRIDGE_GATEWAY_BINARY")

        node_dir = base_dir / "mega"
        node_dir.mkdir(parents=True, exist_ok=True)
        node = NodeRuntime(
            name="mega-physical-01",
            board=BOARD_MEGA,
            metadata=metadata,
            firmware_path=firmware,
            temp_dir=node_dir,
            status_file=status_file,
            pty_path=port,
        )

        # Probe the live board directly before starting the daemon. This verifies
        # HDLC framing, RPC response metadata and the v2 HMAC challenge/response.
        if not wait_for_firmware_uart_ready(port, timeout=timeout_seconds):
            raise RuntimeError("Physical Mega did not complete authenticated UART/HDLC LinkSync")

        spawn_daemon_for_node(node, port, state)
        if not wait_for_node_ready(status_file, timeout=timeout_seconds):
            raise RuntimeError("Daemon did not synchronize with the physical Mega and discover capabilities")

        if not wait_for_log_marker(state, "PHYSICAL_MEGA_PW_LOG_ACCEPTANCE"):
            raise RuntimeError("Physical Mega pw_log marker was not received and detokenized by the daemon")

        if asyncio.run(verify_mesh_interoperability((node,))):
            logger.info("Physical Mega RPC, EEPROM round-trip and MCU file-upload checks passed")
        else:
            raise RuntimeError("Physical Mega service or pw_transfer acceptance checks failed")

        if not asyncio.run(verify_physical_rpc_stress(node)):
            raise RuntimeError("Physical Mega repeated UART/HDLC RPC stress failed")

        if not asyncio.run(verify_eeprom_interruption_recovery(node, state)):
            raise RuntimeError("Physical Mega pw_transfer disconnect/reconnect EEPROM recovery failed")

        if not status_file.is_file() or not audit_post_execution_status(status_file):
            raise RuntimeError("Physical Mega post-run status audit failed")

        if not audit_gateway_pw_metrics(min_device_sessions=1, min_dispatches=1):
            raise RuntimeError("Gateway pw_metric audit did not observe the physical Mega session")

        success = True
        logger.info(
            "PHYSICAL MEGA ACCEPTANCE PASSED",
            port=port,
            board=BOARD_MEGA.label,
            firmware=str(firmware),
        )
        return True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        logger.error("Physical Mega acceptance failed", error=str(exc), exc_info=True)
        return False
    finally:
        daemon_procs = node.procs if node is not None else []
        terminate_process_tree(daemon_procs, timeout=5.0)
        if gateway_proc is not None:
            terminate_process_tree([gateway_proc], timeout=3.0)
        cleanup_paths(base_dir)
        if not success:
            logger.error("Physical Mega harness finished with failures", port=port)


cli = typer.Typer(
    help="Physical Arduino Mega 2560 acceptance tests (real UART; not simavr).",
    add_completion=False,
)


@cli.command()
def main(
    port: Annotated[str, typer.Option("--port", "-p", help="Physical Mega serial port, e.g. /dev/ttyACM0")],
    timeout: Annotated[float, typer.Option("--timeout", help="UART and daemon synchronization timeout")] = (
        DEFAULT_TIMEOUT_SECONDS
    ),
    no_upload: Annotated[bool, typer.Option("--no-upload", help="Test firmware already flashed on the Mega")] = False,
    allow_eeprom_overwrite: Annotated[
        bool,
        typer.Option(
            "--allow-eeprom-overwrite", help="Explicitly permit overwriting the full 4,080-byte EEPROM test resource"
        ),
    ] = False,
) -> None:
    """Compile/flash MeshFullServices and exercise the physical board."""
    if not run_physical_mega(
        port,
        timeout_seconds=timeout,
        upload=not no_upload,
        allow_eeprom_overwrite=allow_eeprom_overwrite,
    ):
        raise typer.Exit(code=1)


if __name__ == "__main__":
    cli()
