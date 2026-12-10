"""Shared Pigweed ``pw_emu`` hardware emulation session and matrix orchestration."""

from __future__ import annotations

import codecs
import contextlib
import os
import socket
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import structlog
import typer
from pw_emu.core import Error as PwEmuError
from pw_emu.frontend import Emulator
from pw_hdlc.decode import FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_metric_proto import metric_service_pb2
from pw_rpc.callback_client.errors import RpcError as PwRpcError, RpcTimeout as PwRpcTimeout
from pw_rpc.callback_client.impl import Impl as PwCallbackClientImpl
from pw_rpc.client import Client as PwRpcClient
from pw_rpc.descriptors import Channel as PwRpcChannel, Service as PwRpcService, Services as PwRpcServices

from tools.ci.bazel_firmware import build_firmware_with_bazel
from tools.console.pw_bridge_console import build_detokenizer, collect_metrics_tree
from tools.emulation.emulation_pki import get_emulation_pki
from tools.emulation.emulation_runner import (
    CLOUD_HOST,
    CLOUD_PORT,
    EmulationState,
    audit_post_execution_status,
    default_client_test_paths,
    ensure_cloud_gateway,
    resolve_firmware_token_database,
    run_client_scripts,
    setup_fake_uci,
    write_matrix_summary,
)
from tools.emulation.process_utils import (
    cleanup_paths,
    start_daemon_thread,
    stream_pump,
    terminate_process_tree,
    wait_for_tcp_ready,
)
from tools.emulation.stack_metrics import (
    extract_latest_mcu_stack_watermark,
    write_stack_watermark_report,
)

logger = structlog.get_logger("pw_emu_runner")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_METRIC_SERVICES = PwRpcServices(
    [PwRpcService.from_descriptor(desc) for desc in cast(Any, metric_service_pb2).DESCRIPTOR.services_by_name.values()]
)


@dataclass(frozen=True, slots=True)
class PwEmuTargetProfile:
    """Canonical metadata describing one Pigweed ``pw_emu`` hardware backend."""

    engine_name: str
    device_id: str
    default_board: str
    artifact_filename: str
    title: str
    engine_label: str
    architecture: str
    sync_timeout_floor: float = 150.0
    gateway_timeout: float = 15.0
    measurement_source: str = ""
    watermark_log_title: str = ""
    missing_tool_label: str = ""
    skipped_compile_label: str = "⚠️ Skipped"


def resolve_gateway_binary() -> Path:
    """Return the standalone gateway ELF binary path used to detokenize ``pw_metric`` names."""
    return Path(
        os.environ.get("MCUBRIDGE_GATEWAY_BINARY")
        or _REPO_ROOT / "bazel-bin/mcubridge-gateway-cpp/mcubridge-gateway-cpp"
    )


class TlsMetricSession:
    """Serialized TLS 1.3 + HDLC + pw_rpc session dedicated to MetricService queries."""

    def __init__(self, sock: ssl.SSLSocket) -> None:
        self._sock = sock
        self._sock.settimeout(0.05)
        self._io_lock = threading.Lock()
        self._decoder = FrameDecoder()
        self._stop = threading.Event()
        self._closed = False
        self.errors: list[OSError] = []
        self.rpc_client = PwRpcClient(
            PwCallbackClientImpl(),
            [PwRpcChannel(1, self._send_rpc_packet)],
            _METRIC_SERVICES,
        )
        self._reader_thread = start_daemon_thread(self._pump_incoming, "gateway-metrics-reader")

    def _send_rpc_packet(self, payload: bytes) -> None:
        frame = ui_frame(1, payload)
        with self._io_lock:
            if self._closed:
                raise OSError("TLS gateway metrics socket is closed")
            self._sock.sendall(frame)

    def _pump_incoming(self) -> None:
        while not self._stop.is_set():
            with self._io_lock:
                if self._closed:
                    return
                try:
                    chunk = self._sock.recv(4096)
                except (TimeoutError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                    continue
                except OSError as exc:
                    if not self._stop.is_set():
                        self.errors.append(exc)
                    return
            if not chunk:
                return
            for frame in self._decoder.process(chunk):
                if frame.ok() and frame.address == 1:
                    self.rpc_client.process_packet(frame.data)

    def close(self) -> None:
        self._stop.set()
        self._reader_thread.join(timeout=2.0)
        with self._io_lock:
            if not self._closed:
                self._closed = True
                self._sock.close()


def open_tls_client_socket(host: str, port: int, timeout_s: float) -> ssl.SSLSocket:
    """Open a mutually authenticated TLS 1.3 client socket to the emulation gateway."""
    pki = get_emulation_pki()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(pki.ca_cert))
    ctx.load_cert_chain(certfile=str(pki.client.cert), keyfile=str(pki.client.key))
    raw_sock = socket.create_connection((host, port), timeout=timeout_s)
    try:
        return ctx.wrap_socket(raw_sock, server_hostname=host)
    except OSError:
        raw_sock.close()
        raise


def fetch_gateway_pw_metrics(
    host: str = CLOUD_HOST,
    port: int = CLOUD_PORT,
    *,
    timeout_s: float = 5.0,
    gateway_binary: Path | None = None,
) -> dict[str, Any]:
    """Query ``pw.metric.proto.MetricService/Get`` on the live emulation gateway."""
    binary = gateway_binary if gateway_binary is not None else resolve_gateway_binary()
    detokenizer, _resolved = build_detokenizer(token_database=binary if binary.is_file() else None)
    session = TlsMetricSession(open_tls_client_socket(host, port, timeout_s))
    try:
        metrics = collect_metrics_tree(session.rpc_client.channel(1).rpcs, detokenizer, timeout_s=timeout_s)
        if session.errors:
            raise RuntimeError(f"Gateway MetricService transport error: {session.errors[0]}")
        return metrics
    finally:
        session.close()


def audit_gateway_pw_metrics(
    host: str = CLOUD_HOST,
    port: int = CLOUD_PORT,
    *,
    timeout_s: float = 5.0,
    min_device_sessions: int = 1,
    min_dispatches: int = 0,
) -> bool:
    """Audit live gateway ``pw_metric`` counters after an emulation session."""
    try:
        metrics = fetch_gateway_pw_metrics(host=host, port=port, timeout_s=timeout_s)
    except (OSError, RuntimeError, ValueError, PwRpcError, PwRpcTimeout) as exc:
        logger.error("Pigweed MetricService gateway audit failed", error=str(exc))
        return False

    gateway_obj: object = metrics.get("gateway")
    if not isinstance(gateway_obj, dict):
        logger.error("Gateway MetricService response missing 'gateway' group", keys=sorted(metrics.keys()))
        return False

    gw = cast(dict[str, Any], gateway_obj)
    anomalies: list[str] = []
    if int(gw.get("device_sessions_opened", 0)) < min_device_sessions:
        anomalies.append(f"device_sessions_opened={gw.get('device_sessions_opened')} < {min_device_sessions}")
    if int(gw.get("client_sessions_opened", 0)) < 1:
        anomalies.append(f"client_sessions_opened={gw.get('client_sessions_opened')} < 1")
    if int(gw.get("dispatches_total", 0)) < min_dispatches:
        anomalies.append(f"dispatches_total={gw.get('dispatches_total')} < {min_dispatches}")
    if int(gw.get("acl_denials_total", 0)) != 0:
        anomalies.append(f"acl_denials_total={gw.get('acl_denials_total')} != 0")

    if anomalies:
        logger.error("Pigweed MetricService gateway audit detected anomalies", anomalies=anomalies, gateway=gw)
        return False

    logger.info("Pigweed MetricService gateway audit passed", gateway=gw)
    return True


def verify_pw_emu_reset_recovery(
    emu: Emulator,
    state: EmulationState,
    *,
    engine_name: str,
    timeout_seconds: float = 30.0,
    after_reset: Callable[[Emulator], None] | None = None,
) -> bool:
    """Trigger a live ``pw_emu`` hardware reset and verify daemon link re-synchronization."""
    state.sync_event.clear()
    state.capabilities_event.clear()
    try:
        emu.reset()
        if after_reset is not None:
            after_reset(emu)
    except (PwEmuError, OSError) as exc:
        logger.error("Hardware reset via pw_emu failed", engine=engine_name, error=str(exc))
        return False

    if not state.sync_event.wait(timeout=timeout_seconds):
        logger.error("MCU/daemon link failed to re-synchronize after pw_emu reset", engine=engine_name)
        return False
    state.capabilities_event.wait(timeout=min(30.0, timeout_seconds))
    logger.info("Hardware reset recovery verified via pw_emu", engine=engine_name)
    return True


@contextlib.contextmanager
def prepend_to_path(directory: Path) -> Generator[None]:
    """Temporarily prepend ``directory`` to PATH so ``pw_emu`` resolves the selected binary."""
    old_path = os.environ.get("PATH")
    dir_str = str(directory)
    if old_path and old_path.split(os.pathsep)[0] == dir_str:
        yield
        return
    os.environ["PATH"] = f"{dir_str}{os.pathsep}{old_path}" if old_path else dir_str
    try:
        yield
    finally:
        if old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = old_path


def stop_pw_emu_emulator(emu: Emulator | None, *, label: str) -> None:
    """Stop a running ``pw_emu`` Emulator cleanly without masking prior errors."""
    if emu is None:
        return
    try:
        emu.stop()
    except (PwEmuError, OSError) as exc:
        logger.debug("Ignoring expected error while stopping pw_emu emulator", engine=label, error=str(exc))


def _record_watermark_and_log(
    profile: PwEmuTargetProfile,
    state: EmulationState,
    firmware_path: Path,
    wdir: Path,
    log_dir: Path | None,
) -> None:
    if profile.measurement_source:
        with state.lock:
            log_lines = [line for _src, line in state.output_lines]
        watermark = extract_latest_mcu_stack_watermark(log_lines, default_arch=profile.architecture)
        if watermark is not None:
            metrics_env = os.environ.get(f"{profile.engine_name.upper()}_METRICS_DIR")
            metrics_dir = Path(metrics_env) if metrics_env else (log_dir or firmware_path.parent)
            target_slug = firmware_path.parent.name or profile.default_board.replace(":", "-")
            report_path = write_stack_watermark_report(
                metrics_dir,
                target_slug,
                stack_used_bytes=int(watermark["stack_used_bytes"]),
                stack_budget_bytes=int(watermark["stack_budget_bytes"]),
                stack_margin_bytes=int(watermark["stack_margin_bytes"]),
                extra={"arch": watermark["arch"], "measurement_source": profile.measurement_source},
            )
            logger.info(
                profile.watermark_log_title,
                target=target_slug,
                stack_used_bytes=watermark["stack_used_bytes"],
                stack_budget_bytes=watermark["stack_budget_bytes"],
                stack_margin_bytes=watermark["stack_margin_bytes"],
                report=str(report_path),
            )
    if log_dir is not None:
        internal_log = wdir / f"{profile.engine_name}.log"
        log_file = log_dir / f"{profile.engine_name}_execution.log"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            with log_file.open("w", encoding="utf-8") as f:
                for src, line in state.output_lines:
                    f.write(f"[{src}] {line}\n")
                if internal_log.exists():
                    f.write(f"\n=== {profile.engine_name.upper()} INTERNAL LOG ===\n")
                    max_inline_bytes = 512 * 1024
                    file_size = internal_log.stat().st_size
                    with internal_log.open("rb") as src_log:
                        if file_size > max_inline_bytes:
                            src_log.seek(file_size - max_inline_bytes)
                            # Align to the next UTF-8 leading byte if seek landed mid-sequence.
                            while (peek := src_log.read(1)) and (peek[0] & 0xC0) == 0x80:
                                pass
                            if peek:
                                src_log.seek(-1, os.SEEK_CUR)
                            f.write(f"[truncated to last {max_inline_bytes} bytes of {file_size}]\n")
                        decoder = codecs.getincrementaldecoder("utf-8")()
                        while chunk := src_log.read(65536):
                            f.write(decoder.decode(chunk, final=False))
                        f.write(decoder.decode(b"", final=True))
            # Keep the raw emulator trace separate from the combined transcript.
            if internal_log.is_file():
                shutil.copy2(internal_log, log_dir / internal_log.name)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Could not write execution log", path=str(log_file), error=str(exc))


def _write_session_diagnostics(
    profile: PwEmuTargetProfile,
    wdir: Path,
    log_dir: Path | None,
    state: EmulationState,
    emu: Emulator | None,
    daemon_proc: subprocess.Popen[str] | None,
    gateway_proc: subprocess.Popen[str] | None,
    firmware_path: Path,
) -> None:
    """Persist a redacted snapshot of emulator, process, firmware, and daemon state."""
    if log_dir is None:
        return
    try:
        import hashlib
        import json

        log_dir.mkdir(parents=True, exist_ok=True)
        with state.lock:
            output_lines = list(state.output_lines)
            sync_seen = state.sync_event.is_set()
            capabilities_seen = state.capabilities_event.is_set()
        status_path = Path(os.environ.get("MCUBRIDGE_STATUS_FILE", "/tmp/mcubridge_status.json"))
        status: object = None
        if status_path.is_file():
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                status = {"read_error": str(exc)}
        workspace_files: list[dict[str, str | int]] = []
        if wdir.exists():
            artifact_root = log_dir / f"{profile.engine_name}_pw_emu_workspace"
            for path in sorted(wdir.rglob("*")):
                if path.is_file():
                    try:
                        relative = path.relative_to(wdir)
                        size = path.stat().st_size
                        workspace_files.append({"path": str(relative), "size": size})
                        # Preserve emulator-generated logs, configs, traces, and
                        # small diagnostic dumps before the temporary workspace is removed.
                        if size <= 50 * 1024 * 1024:
                            target = artifact_root / relative
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(path, target)
                    except OSError as exc:
                        logger.warning(
                            "Could not preserve pw_emu workspace file",
                            engine=profile.engine_name,
                            path=str(path),
                            error=str(exc),
                        )
        try:
            digest = hashlib.sha256(firmware_path.read_bytes()).hexdigest()
            firmware_size = firmware_path.stat().st_size
        except OSError as exc:
            digest = f"unavailable: {exc}"
            firmware_size = None
        snapshot = {
            "engine": profile.engine_name,
            "firmware": {"path": str(firmware_path), "size": firmware_size, "sha256": digest},
            "workspace": str(wdir),
            "workspace_files": workspace_files,
            "sync_event": sync_seen,
            "capabilities_event": capabilities_seen,
            "daemon": {
                "pid": getattr(daemon_proc, "pid", None) if daemon_proc is not None else None,
                "returncode": daemon_proc.poll() if daemon_proc is not None else None,
            },
            "gateway": {
                "pid": getattr(gateway_proc, "pid", None) if gateway_proc is not None else None,
                "returncode": gateway_proc.poll() if gateway_proc is not None else None,
            },
            "emulator_started": emu is not None,
            "status_file": str(status_path),
            "status": status,
            "recent_output": [{"source": source, "line": line} for source, line in output_lines[-500:]],
        }
        target = log_dir / f"{profile.engine_name}_diagnostics.json"
        target.write_text(json.dumps(snapshot, indent=2, default=str) + "\n", encoding="utf-8")
        logger.info(
            "Emulation diagnostic snapshot written",
            engine=profile.engine_name,
            path=str(target),
            output_lines=len(output_lines),
            workspace_files=len(workspace_files),
            sync_seen=sync_seen,
            capabilities_seen=capabilities_seen,
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Could not write emulation diagnostic snapshot", engine=profile.engine_name, error=str(exc))


def run_pw_emu_session(
    profile: PwEmuTargetProfile,
    firmware_path: Path,
    start_emulator: Callable[[Path], tuple[Emulator, str]],
    *,
    led_builtin_pin: int,
    test_scripts: list[Path],
    timeout_seconds: float,
    log_dir: Path | None = None,
    on_started: Callable[[str], None] | None = None,
    on_teardown: Callable[[Path, EmulationState, Emulator | None], None] | None = None,
    verify_reset: bool = False,
    after_reset: Callable[[Emulator], None] | None = None,
) -> bool:
    """Execute one full E2E session against a Pigweed ``pw_emu`` hardware emulator."""
    state = EmulationState()
    wdir = Path(tempfile.mkdtemp(prefix=f"pw_emu_{profile.engine_name}_"))
    emu: Emulator | None = None
    daemon_proc: subprocess.Popen[str] | None = None
    gateway_proc: subprocess.Popen[str] | None = None
    fake_uci_dir: Path | None = None
    storage_path: Path | None = None

    try:
        gateway_proc = ensure_cloud_gateway(state)
        if not wait_for_tcp_ready(CLOUD_HOST, CLOUD_PORT, timeout=profile.gateway_timeout):
            logger.error("Gateway did not start in time", engine=profile.engine_name)
            return False

        try:
            emu, pty_path = start_emulator(wdir)
        except (PwEmuError, OSError) as exc:
            logger.error("Failed to start emulator via pw_emu", engine=profile.engine_name, error=str(exc))
            return False

        if on_started is not None:
            on_started(pty_path)

        fake_uci_dir, storage_path, daemon_env = setup_fake_uci(
            pty_path,
            device_id=profile.device_id,
            token_database=resolve_firmware_token_database(firmware_path),
            label=f"{profile.engine_name} runner",
        )

        daemon_cmd = [sys.executable, "-u", "-m", "mcubridge.daemon"]
        logger.info("Spawning mcubridge daemon", engine=profile.engine_name, cmd=daemon_cmd)
        daemon_proc = subprocess.Popen(
            daemon_cmd,
            env=daemon_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        start_daemon_thread(stream_pump, "daemon-stdout", daemon_proc.stdout, state.on_line, "daemon-stdout")
        start_daemon_thread(stream_pump, "daemon-stderr", daemon_proc.stderr, state.on_line, "daemon-stderr")

        time.sleep(0.5)
        if daemon_proc.poll() is not None:
            logger.error("Daemon exited prematurely", engine=profile.engine_name, returncode=daemon_proc.returncode)
            return False

        logger.info("Waiting for MCU/daemon link cryptographic synchronization...", engine=profile.engine_name)
        if not state.sync_event.wait(timeout=max(timeout_seconds, profile.sync_timeout_floor)):
            logger.error("MCU/daemon link failed to synchronize within timeout", engine=profile.engine_name)
            return False

        logger.info(
            "MCU/daemon link synchronized! Waiting for post-handshake capabilities...", engine=profile.engine_name
        )
        state.capabilities_event.wait(timeout=30.0)
        time.sleep(1.0)

        ok = run_client_scripts(test_scripts, device_id=profile.device_id, led_builtin_pin=led_builtin_pin)
        if ok and verify_reset:
            ok = verify_pw_emu_reset_recovery(
                emu,
                state,
                engine_name=profile.engine_name,
                timeout_seconds=max(timeout_seconds, profile.sync_timeout_floor),
                after_reset=after_reset,
            )
        return (
            ok and audit_post_execution_status() and audit_gateway_pw_metrics(min_dispatches=1 if test_scripts else 0)
        )
    finally:
        # Snapshot state before stopping processes or deleting pw_emu's workspace.
        _write_session_diagnostics(profile, wdir, log_dir, state, emu, daemon_proc, gateway_proc, firmware_path)
        procs: list[subprocess.Popen[Any]] = [p for p in (daemon_proc, gateway_proc) if p is not None]
        terminate_process_tree(procs, timeout=5.0)
        stop_pw_emu_emulator(emu, label=profile.engine_name)
        cleanup_paths(fake_uci_dir, storage_path)
        if on_teardown is not None:
            on_teardown(wdir, state, emu)
        elif profile.measurement_source or log_dir is not None:
            _record_watermark_and_log(profile, state, firmware_path, wdir, log_dir)
        cleanup_paths(wdir)


def run_hardware_matrix(
    profile: PwEmuTargetProfile,
    sketch_path: Path,
    *,
    boards: Sequence[tuple[str, str]],
    repo_root: Path,
    run_board: Callable[[str, Path, Path, Path, list[Path], float], bool],
    timeout_seconds: float = 90.0,
    test_scripts: list[Path] | None = None,
    tool_installed: bool = True,
    mirror_dir: Path | None = None,
) -> int:
    """Compile and emulate every board in ``boards`` and emit Markdown/JSON matrix summaries."""
    build_base_dir = repo_root / "build" / profile.engine_name
    summary_env = os.environ.get(f"{profile.engine_name.upper()}_METRICS_DIR")
    summary_dir = Path(summary_env) if summary_env else build_base_dir
    summary_dir.mkdir(parents=True, exist_ok=True)
    build_base_dir.mkdir(parents=True, exist_ok=True)

    test_paths = default_client_test_paths() if test_scripts is None else test_scripts
    compilation_status: list[str] = []
    emulation_status: list[str] = []
    fail_count = 0

    for board_fqbn, board_name in boards:
        out_dir = build_base_dir / board_fqbn.replace(":", "-")
        out_dir.mkdir(parents=True, exist_ok=True)
        artifact = out_dir / profile.artifact_filename
        artifact.unlink(missing_ok=True)

        logger.info(
            "Building firmware with Bazel for hardware emulation matrix",
            engine=profile.engine_name,
            board=board_fqbn,
            name=board_name,
        )
        try:
            artifacts = build_firmware_with_bazel(sketch_path, board_fqbn, out_dir, repo_root=repo_root)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Bazel firmware build failed", board=board_fqbn, error=str(exc))
            compilation_status.append("❌ Failed")
            emulation_status.append("⏭️ Not run (compilation failed)")
            fail_count += 1
            continue

        if artifacts is None or not artifact.exists():
            compilation_status.append(profile.skipped_compile_label)
            emulation_status.append("⏭️ Skipped (No binary)")
        else:
            compilation_status.append("✅ Compiled")
            if not tool_installed:
                emulation_status.append(profile.missing_tool_label)
                continue
            if run_board(board_fqbn, out_dir, artifact, summary_dir, test_paths, timeout_seconds):
                logger.info("Emulation PASSED for board", engine=profile.engine_name, board=board_fqbn)
                emulation_status.append("✅ Passed (100% E2E)")
            else:
                logger.error("Emulation FAILED for board", engine=profile.engine_name, board=board_fqbn)
                emulation_status.append("❌ Failed")
                fail_count += 1

    write_matrix_summary(
        summary_dir,
        prefix=profile.engine_name,
        title=profile.title,
        engine_label=profile.engine_label,
        architecture=profile.architecture,
        boards=boards,
        compilation_status=compilation_status,
        emulation_status=emulation_status,
        mirror_dir=mirror_dir,
    )
    return fail_count


def run_hardware_cli(
    profile: PwEmuTargetProfile,
    *,
    firmware: Path | None,
    board: str,
    sketch: Path | None,
    scripts: list[str] | None,
    timeout: float,
    run_matrix_fn: Callable[[Path, float, list[Path] | None], int],
    run_single_fn: Callable[[Path, list[Path], float], bool],
) -> None:
    """Shared CLI dispatcher for single-image and matrix hardware emulation runners."""
    if sketch is not None:
        if not sketch.exists():
            raise typer.BadParameter(f"Sketch does not exist: {sketch}")
        fail_count = run_matrix_fn(sketch, timeout, [Path(s) for s in scripts] if scripts else None)
        if fail_count != 0:
            sys.exit(fail_count)
        return

    effective_fw = firmware or Path(
        f"build/{profile.engine_name}/{board.replace(':', '-')}/{profile.artifact_filename}"
    )
    if not effective_fw.exists():
        logger.warning("Firmware artifact not found", engine=profile.engine_name, path=str(effective_fw))
        sys.exit(1)

    test_paths = [Path(s) for s in scripts] if scripts else default_client_test_paths()
    if not run_single_fn(effective_fw, test_paths, timeout):
        logger.error("Hardware emulation suite failed!", engine=profile.engine_name)
        sys.exit(1)
    logger.info("Hardware emulation completed successfully!", engine=profile.engine_name)
