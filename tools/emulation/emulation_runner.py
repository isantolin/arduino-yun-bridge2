#!/usr/bin/env python3
"""[MIL-SPEC/SIL-2] Canonical Hardware Emulation Runner & Shared Infrastructure.

Direct PTY-PTY link via socat, with MCU opening its PTY directly.
Provides canonical shared primitives (EmulationState, gateway lifecycle, fake UCI
environment setup, in-process client script execution, post-execution status audit,
and matrix summary generation) for simavr, Renode, QEMU, and fleet mesh runners.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, cast

import structlog
import tenacity
import typer

from mcubridge.config.logging import configure_logging
from mcubridge.protocol import config_schema_pb2, protocol
from tools.arduino_core_metadata import read_metadata_json
from tools.audit.audit_bridge_status import audit_status_dict
from tools.emulation.emulation_pki import EMULATION_CLIENT_ID, get_emulation_pki
from tools.emulation.process_utils import (
    cleanup_paths,
    start_daemon_thread,
    stream_pump,
    terminate_process_tree,
    wait_for_path_ready,
    wait_for_tcp_ready,
    write_fake_uci_module,
)

repo_root = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)

SOCAT_PORT0 = "/tmp/ttyBRIDGE0"
CLOUD_HOST = "127.0.0.1"
CLOUD_PORT = protocol.DEFAULT_CLOUD_PORT
DEFAULT_SHARED_SECRET = "8c6ecc8216447ee1525c0743737f3a5c0eef0c03a045ab50e5ea95687e826ebe"
QEMU_LISTEN_MARKER = "QEMU waiting for connection"
CORE_METADATA_PATH = repo_root / "build" / "emulation" / "arduino_core_metadata.json"
PW_EMU_CONFIG_PATH = repo_root / "pigweed.json"

_SYNC_MARKERS = (
    "MCU link synchronised",
    "MCU link synchronized",
    "Handshake synchronization complete",
    '"new_state": "SYNCHRONIZED"',
)

configure_logging(console=True)
logger = structlog.get_logger("emulation-runner")


def default_output_lines() -> list[tuple[str, str]]:
    return []


def default_client_test_paths() -> list[Path]:
    examples = repo_root / "mcubridge-client-examples"
    return [
        examples / "tests" / "test_smoke_connection.py",
        examples / "examples" / "led13_test.py",
        examples / "examples" / "console_test.py",
        examples / "examples" / "mailbox_read_test.py",
    ]


@dataclass
class EmulationState:
    """Canonical thread-safe log collector and lifecycle synchronization state."""

    output_lines: list[tuple[str, str]] = field(default_factory=default_output_lines)
    lock: threading.Lock = field(default_factory=threading.Lock)
    sync_event: threading.Event = field(default_factory=threading.Event)
    capabilities_event: threading.Event = field(default_factory=threading.Event)
    listening_event: threading.Event = field(default_factory=threading.Event)

    def on_line(self, line: str, source: str) -> None:
        if source == "qemu" and QEMU_LISTEN_MARKER in line:
            self.listening_event.set()
        clean = line.strip()
        if not clean:
            return
        with self.lock:
            self.output_lines.append((source, clean))
            logger.info("Process output", source=source, line=clean)
            if "Capabilities discovery complete" in clean or "MCU capabilities received" in clean:
                self.capabilities_event.set()
                self.sync_event.set()
            elif any(marker in clean for marker in _SYNC_MARKERS):
                self.sync_event.set()


def ensure_cloud_gateway(state: EmulationState) -> subprocess.Popen[str] | None:
    """Start Managed Cloud Gateway if not already listening (Rule 2.1 / Rule 19)."""
    gateway_proc: subprocess.Popen[str] | None = None
    if not wait_for_tcp_ready(CLOUD_HOST, CLOUD_PORT, timeout=1.0):
        logger.info("Starting Managed Cloud Gateway...")
        gateway_env = dict(os.environ, PYTHONUNBUFFERED="1")
        gateway_env.setdefault("GCOV_PREFIX", tempfile.mkdtemp(prefix="mcubridge_gw_gcov_"))
        gateway_bin = Path(
            os.environ.get("MCUBRIDGE_GATEWAY_BINARY")
            or repo_root / "bazel-bin/mcubridge-gateway-cpp/mcubridge-gateway-cpp"
        )
        if not gateway_bin.is_file():
            logger.error(
                "Standalone Gateway binary not found; build mcubridge-gateway-cpp or set MCUBRIDGE_GATEWAY_BINARY",
                path=str(gateway_bin),
            )
            return None
        pki = get_emulation_pki()
        pki.export_client_env()
        acl_path = Path(tempfile.mkdtemp(prefix="mcubridge_gw_acl_")) / "gateway.acl"
        acl_path.write_text(f"{EMULATION_CLIENT_ID} * *\n", encoding="utf-8")
        gateway_cmd = [
            str(gateway_bin),
            "--cert",
            str(pki.gateway.cert),
            "--key",
            str(pki.gateway.key),
            "--client-ca",
            str(pki.ca_cert),
            "--acl",
            str(acl_path),
            "--staging-dir",
            str(acl_path.parent / "staging"),
            "--bind",
            CLOUD_HOST,
            "--port",
            str(CLOUD_PORT),
        ]
        gateway_proc = subprocess.Popen(
            gateway_cmd, env=gateway_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        start_daemon_thread(stream_pump, "gateway", gateway_proc.stdout, state.on_line, "gateway")

    if not wait_for_tcp_ready(CLOUD_HOST, CLOUD_PORT, timeout=30.0):
        logger.error("Cloud Gateway not available after spawn")
        if gateway_proc is not None:
            terminate_process_tree([gateway_proc], timeout=1.0)
        return None
    return gateway_proc


def prepare_emulator_fs(fs_root: Path) -> None:
    """Ensure emulator filesystem root directory is clean and prepared."""
    if fs_root.exists():
        try:
            shutil.rmtree(fs_root)
        except OSError as exc:
            logger.error("Failed to clean emulator FS root", path=str(fs_root), error=str(exc))
    fs_root.mkdir(parents=True, exist_ok=True)


def resolve_firmware_token_database(firmware_path: Path) -> Path | None:
    """Resolve the Pigweed pw_tokenizer database accompanying a firmware artifact."""
    tokens_csv = firmware_path.with_name("tokens.csv")
    if tokens_csv.is_file() and tokens_csv.stat().st_size > 0:
        return tokens_csv
    if firmware_path.suffix == ".elf" and firmware_path.is_file():
        return firmware_path
    sibling_elf = firmware_path.with_name("firmware.elf")
    return sibling_elf if sibling_elf.is_file() else None


def setup_fake_uci(
    slave_name: str,
    *,
    device_id: str = "yun-01",
    shared_secret: str = DEFAULT_SHARED_SECRET,
    base_dir: Path | None = None,
    status_file: Path | None = None,
    emulator_fs_root: Path | None = None,
    token_database: Path | str | None = None,
    p_root: Path = repo_root,
    label: str = "emulation runner",
) -> tuple[Path, Path, dict[str, str]]:
    """Canonical fake UCI directory, LMDB storage, and daemon environment builder (Rule 19)."""
    spool_path: Path | None = None
    if base_dir is not None:
        fake_uci_dir, storage_path, spool_path = base_dir / "uci", base_dir / "storage", base_dir / "spool"
        for d in (fake_uci_dir, storage_path, spool_path):
            d.mkdir(parents=True, exist_ok=True)
        emulator_fs_root = emulator_fs_root or (base_dir / "fs")
    else:
        fake_uci_dir = Path(tempfile.mkdtemp(prefix="mcubridge_uci_"))
        storage_path = Path(tempfile.mkdtemp(prefix="mcubridge_db_"))
        emulator_fs_root = emulator_fs_root or (storage_path / "fs")
    emulator_fs_root.mkdir(parents=True, exist_ok=True)

    pki = get_emulation_pki()
    device_identity = pki.device(device_id)
    pki.export_client_env()
    uci_config: dict[str, str] = {
        "serial_port": slave_name,
        "serial_baud": str(protocol.DEFAULT_BAUDRATE),
        "serial_safe_baud": str(protocol.DEFAULT_SAFE_BAUDRATE),
        "cloud_enabled": "1",
        "cloud_host": CLOUD_HOST,
        "cloud_port": str(CLOUD_PORT),
        "cloud_tls": "1",
        "cloud_tls_insecure": "0",
        "cloud_cafile": str(pki.ca_cert),
        "cloud_certfile": str(device_identity.cert),
        "cloud_keyfile": str(device_identity.key),
        "watchdog_enabled": "0",
        "serial_response_timeout": "60.0",
        "serial_shared_secret": shared_secret,
        "allowed_commands": "*",
        "storage_path": str(storage_path),
        "file_system_root": str(emulator_fs_root),
        "debug": "1",
        **{f"cloud_allow_{f.name}": "1" for f in config_schema_pb2.TopicAuthorization.DESCRIPTOR.fields},
    }
    if spool_path is not None:
        uci_config["cloud_spool_dir"] = str(spool_path)
    write_fake_uci_module(fake_uci_dir, uci_config, label=label)

    extra_paths = [str(fake_uci_dir), str(p_root / "mcubridge"), str(p_root / "mcubridge-client-examples"), str(p_root)]
    curr_pp = os.environ.get("PYTHONPATH", "")
    daemon_env = {
        **os.environ,
        "PYTHONPATH": ":".join(extra_paths + ([curr_pp] if curr_pp else [])),
        "PYTHONUNBUFFERED": "1",
        "MCUBRIDGE_FORCE_UCI": "1",
        "MCUBRIDGE_NON_INTERACTIVE": "1",
        "MCUBRIDGE_LOG_STREAM": "1",
        "MCUBRIDGE_SERIAL_PORT": slave_name,
        "MCUBRIDGE_SERIAL_SAFE_BAUD": str(protocol.DEFAULT_SAFE_BAUDRATE),
        "MCUBRIDGE_SERIAL_BAUD": str(protocol.DEFAULT_BAUDRATE),
        "MCUBRIDGE_SERIAL_RESPONSE_TIMEOUT": "30.0",
        "MCUBRIDGE_SERIAL_SHARED_SECRET": shared_secret,
        "MCUBRIDGE_DISABLE_METRICS": "1",
        "MCUBRIDGE_STORAGE_PATH": str(storage_path),
        "MCUBRIDGE_CLOUD_ENABLED": "1",
        "MCUBRIDGE_CLOUD_HOST": CLOUD_HOST,
        "MCUBRIDGE_CLOUD_PORT": str(CLOUD_PORT),
        "MCUBRIDGE_GATEWAY_HOST": CLOUD_HOST,
        "MCUBRIDGE_GATEWAY_PORT": str(CLOUD_PORT),
        "MCUBRIDGE_DEVICE_ID": device_id,
        "MCUBRIDGE_DEBUG": "1",
        "MCUBRIDGE_FILE_SYSTEM_ROOT": str(emulator_fs_root),
    }
    if status_file is not None:
        daemon_env["MCUBRIDGE_STATUS_FILE"] = str(status_file)
    if spool_path is not None:
        daemon_env["MCUBRIDGE_CLOUD_SPOOL_DIR"] = str(spool_path)
    if token_database is not None and (token_db_path := Path(token_database)).is_file():
        daemon_env["MCUBRIDGE_TOKEN_DATABASE"] = str(token_db_path)
    return fake_uci_dir, storage_path, daemon_env


def wait_for_daemon_sync(status_file: Path, timeout: float = 15.0, *, require_capabilities: bool = False) -> bool:
    """Wait for Daemon/MCU synchronization (and optionally capabilities) using declarative tenacity retry."""

    def _is_synced() -> bool:
        if not status_file.exists():
            return False
        try:
            raw_obj = json.loads(status_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return False
        if not isinstance(raw_obj, dict):
            return False
        data = cast(dict[str, object], raw_obj)
        metrics = cast(dict[str, object], data["metrics"]) if isinstance(data.get("metrics"), dict) else {}
        bridge = cast(dict[str, object], data["bridge"]) if isinstance(data.get("bridge"), dict) else {}
        is_sync = (
            (metrics.get("link_state") == "connected" and metrics.get("handshake_state") == "synchronized")
            or bridge.get("is_synchronized") is True
            or bridge.get("synchronised") is True
            or any(
                isinstance(n := bridge.get(k), dict) and cast(dict[str, object], n).get("synchronised") is True
                for k in ("serial_link", "handshake")
            )
        )
        caps = bridge.get("capabilities")
        has_caps = isinstance(caps, dict) and bool(cast(dict[str, object], caps))
        return is_sync and (has_caps if require_capabilities else True)

    retryer = tenacity.Retrying(
        stop=tenacity.stop_after_delay(timeout),
        wait=tenacity.wait_fixed(0.25),
        retry=tenacity.retry_if_result(lambda ok: not ok),
        reraise=False,
    )
    try:
        return retryer(_is_synced)
    except tenacity.RetryError:
        return False


def run_client_script(script_path: Path, device_id: str = "yun-01", led_builtin_pin: int | None = None) -> bool:
    """Execute client test script directly in-process via module main or runpy (Rule 19 / Rule 37)."""
    logger.info("Executing client test in-process", script=script_path.name)
    try:
        spec = importlib.util.spec_from_file_location(script_path.stem, script_path)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[script_path.stem] = mod
            spec.loader.exec_module(mod)
            main_fn = getattr(mod, "main", None)
            if callable(main_fn):
                params = inspect.signature(main_fn).parameters
                defaults: dict[str, object] = {"host": CLOUD_HOST, "port": CLOUD_PORT, "device_id": device_id}
                kwargs = {k: v for k, v in defaults.items() if k in params}
                if "led_builtin_pin" in params:
                    if led_builtin_pin is None:
                        raise ValueError(f"{script_path.name} requires LED_BUILTIN from its Arduino core")
                    kwargs["led_builtin_pin"] = led_builtin_pin
                main_fn(**kwargs)
                logger.info("Script execution passed", script=script_path.name)
                return True

        orig_argv = sys.argv[:]
        try:
            sys.argv = [str(script_path), "--device-id", device_id]
            runpy.run_path(str(script_path), run_name="__main__")
        finally:
            sys.argv = orig_argv
        logger.info("Script execution passed", script=script_path.name)
        return True
    except SystemExit as exc:
        if exc.code in (0, None):
            logger.info("Script execution passed", script=script_path.name)
            return True
        logger.error("Script exited with error", script=script_path.name, code=exc.code)
        return False
    except (OSError, RuntimeError, ValueError, TypeError, AssertionError) as exc:
        logger.error(
            "Script execution failed", script=script_path.name, error=str(exc) or type(exc).__name__, exc_info=True
        )
        return False


def run_client_scripts(
    test_scripts: Sequence[Path], *, device_id: str = "yun-01", led_builtin_pin: int | None = None
) -> bool:
    """Execute a sequence of client test scripts with MCUBRIDGE_NON_INTERACTIVE=1 (Rule 19)."""
    old = os.environ.get("MCUBRIDGE_NON_INTERACTIVE")
    old_log_stream = os.environ.get("MCUBRIDGE_LOG_STREAM")
    os.environ["MCUBRIDGE_NON_INTERACTIVE"] = "1"
    os.environ["MCUBRIDGE_LOG_STREAM"] = "1"
    try:
        for test_path in test_scripts:
            if not test_path.exists():
                logger.warning("Test script not found, skipping", path=str(test_path))
                continue
            if not run_client_script(test_path, device_id=device_id, led_builtin_pin=led_builtin_pin):
                return False
        return True
    finally:
        if old is None:
            os.environ.pop("MCUBRIDGE_NON_INTERACTIVE", None)
        else:
            os.environ["MCUBRIDGE_NON_INTERACTIVE"] = old
        if old_log_stream is None:
            os.environ.pop("MCUBRIDGE_LOG_STREAM", None)
        else:
            os.environ["MCUBRIDGE_LOG_STREAM"] = old_log_stream


def audit_post_execution_status(status_file: Path = Path("/tmp/mcubridge_status.json")) -> bool:
    """Audit runtime status snapshot and active system health (SIL-2 / Rule 29)."""
    if not status_file.exists():
        logger.warning("Status file does not exist for post-execution audit", path=str(status_file))
        return True
    try:
        status_data = json.loads(status_file.read_text(encoding="utf-8"))
        if not isinstance(status_data, dict):
            logger.error("Status file root is not a dictionary")
            return False
        status_errors = audit_status_dict(cast(dict[str, Any], status_data))
        if status_errors:
            logger.error("Post-execution status health check failed", errors=status_errors)
            for err in status_errors:
                logger.error("Status audit anomaly", error=err)
            return False
        logger.info("Post-execution status health check passed (100% clean)")
        return True
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.error("Failed auditing bridge status", error=str(exc))
        return False


def audit_live_gateway_metrics(min_dispatches: int = 0) -> bool:
    """Audit live gateway ``pw_metric`` counters via Pigweed MetricService."""
    from tools.emulation.pw_emu_runner import audit_gateway_pw_metrics

    return audit_gateway_pw_metrics(min_dispatches=min_dispatches)


def write_matrix_summary(
    summary_dir: Path,
    *,
    prefix: str,
    title: str,
    engine_label: str,
    architecture: str,
    boards: Sequence[tuple[str, str]],
    compilation_status: Sequence[str],
    emulation_status: Sequence[str],
    mirror_dir: Path | None = None,
) -> None:
    """Write canonical Markdown + JSON hardware emulation matrix summary (Rule 19)."""
    summary_file, summary_json_file = summary_dir / f"{prefix}_summary.md", summary_dir / f"{prefix}_summary.json"
    rows = [
        f"### 🔬 {title}\n",
        "| Board / Target | MCU Architecture | Firmware Compilation | Hardware Emulation (PTY/UART) | Result |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]
    boards_data: list[dict[str, str]] = []
    for (fqbn, name), c_stat, e_stat in zip(boards, compilation_status, emulation_status, strict=True):
        overall = "✅ PASS" if "Passed" in e_stat else ("⏭️ SKIPPED" if "Skipped" in e_stat else "❌ FAIL")
        rows.append(f"| **{name}**<br>`{fqbn}` | {architecture} | {c_stat} | {e_stat} | **{overall}** |")
        boards_data.append(
            {
                "board_fqbn": fqbn,
                "board_name": name,
                "architecture": architecture,
                "compilation": c_stat,
                "emulation": e_stat,
                "result": overall,
            }
        )

    summary_content = "\n".join(rows) + "\n"
    summary_file.write_text(summary_content, encoding="utf-8")
    summary_json_file.write_text(
        json.dumps({"engine": engine_label, "boards": boards_data}, indent=2), encoding="utf-8"
    )
    print(summary_content)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary and not os.environ.get("CONSOLIDATE_EMULATION_SUMMARY") and "PYTEST_CURRENT_TEST" not in os.environ:
        try:
            with Path(step_summary).open("a", encoding="utf-8") as f:
                f.write(summary_content)
        except OSError as exc:
            logger.warning("Could not write to GITHUB_STEP_SUMMARY", error=str(exc))

    if mirror_dir is not None and mirror_dir.exists():
        for src in (summary_file, summary_json_file):
            dst = mirror_dir / src.name
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)


def run_emulation(
    firmware_path: Path,
    package_root: Path = Path(),
    run_scripts: list[str] | None = None,
    led_builtin_pin: int | None = None,
) -> None:
    state = EmulationState()
    gateway_proc = ensure_cloud_gateway(state)
    if gateway_proc is None and not wait_for_tcp_ready(CLOUD_HOST, CLOUD_PORT, timeout=1.0):
        logger.error("Standalone Gateway is not available; aborting emulation")
        sys.exit(1)

    Path(SOCAT_PORT0).unlink(missing_ok=True)
    status_file = Path("/tmp/mcubridge_status.json")
    status_file.unlink(missing_ok=True)
    os.environ["MCUBRIDGE_LOG_STREAM"] = "1"
    emulator_fs_root = Path("/tmp/mcubridge-host-fs")
    prepare_emulator_fs(emulator_fs_root)

    logger.info("Starting Unified MCU Emulator via socat EXEC...")
    mcu_proc = subprocess.Popen(
        ["socat", "-d", "-d", f"PTY,link={SOCAT_PORT0},raw,echo=0", f"EXEC:{firmware_path.absolute()},pty,raw,echo=0"],
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    start_daemon_thread(stream_pump, "mcu-socat", mcu_proc.stderr, state.on_line, "mcu")
    if not wait_for_path_ready(SOCAT_PORT0, timeout=10.0, interval=0.1):
        logger.error("Timeout waiting for unified PTY", path=SOCAT_PORT0)
        terminate_process_tree([mcu_proc], timeout=1.0)
        sys.exit(1)

    p_root = package_root.absolute()
    fake_uci_dir, storage_path, daemon_env = setup_fake_uci(
        SOCAT_PORT0,
        device_id="yun-01",
        shared_secret="DEBUG_INSECURE",
        emulator_fs_root=emulator_fs_root,
        p_root=p_root,
        label="e2e runner",
    )
    daemon_cmd = [sys.executable, "-u"]
    if os.environ.get("COVERAGE_FILE"):
        daemon_cmd.extend(["-m", "coverage", "run", "--append", "--rcfile", str(p_root / "pyproject.toml")])
    daemon_cmd.extend(["-m", "mcubridge.daemon"])
    daemon_proc = None
    all_success = True

    try:
        logger.info("Starting Daemon...")
        daemon_proc = subprocess.Popen(
            daemon_cmd, env=daemon_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        start_daemon_thread(stream_pump, "daemon", daemon_proc.stdout, state.on_line, "daemon")
        logger.info("Waiting for Daemon/MCU synchronization...")
        if not wait_for_daemon_sync(status_file, timeout=15.0):
            raise RuntimeError("Synchronization check timed out after 15s; aborting test execution.")
        logger.info("Daemon/MCU synchronization established successfully.")

        for script in run_scripts or ():
            s_path = Path(script)
            if not s_path.exists():
                logger.error("Script not found", script=script)
                all_success = False
                break
            with state.lock:
                lines_before = len(state.output_lines)
            if not run_client_script(s_path, device_id="yun-01", led_builtin_pin=led_builtin_pin):
                all_success = False
                break
            with state.lock:
                new_lines = list(state.output_lines[lines_before:])
            script_errors = [
                f"[{src}] {line}"
                for src, line in new_lines
                if '"level": "error"' in line or '"level":"error"' in line or "MCU > ERROR:" in line
            ]
            if script_errors:
                logger.error(
                    "Script produced unexpected error log events", script=script, error_count=len(script_errors)
                )
                for err in script_errors:
                    logger.error("Unexpected script error", detail=err)
                all_success = False
                break
            time.sleep(1)

        if all_success and (
            not audit_post_execution_status(status_file)
            or not audit_live_gateway_metrics(min_dispatches=1 if run_scripts else 0)
        ):
            all_success = False
    except (OSError, RuntimeError, ValueError) as exc:
        logger.error("Emulation error", error=str(exc))
        all_success = False
    finally:
        terminate_process_tree([p for p in (daemon_proc, mcu_proc, gateway_proc) if p is not None], timeout=2.0)
        cleanup_paths(fake_uci_dir, storage_path)

    if not all_success:
        logger.error("Emulation FAILED.")
        sys.exit(1)
    logger.info("Emulation SUCCESS.")


cli = typer.Typer(description="Hardware Emulation Runner", add_completion=False)


@cli.command()
def main(
    firmware: Annotated[Path, typer.Option("--firmware", description="Path to MCU firmware binary")],
    package_root: Annotated[Path, typer.Option("--package-root", description="Root of mcubridge package")] = Path(),
    run_scripts: Annotated[list[str] | None, typer.Argument(description="Client scripts to run")] = None,
) -> None:
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(repo_root)
    os.environ["MCUBRIDGE_NON_INTERACTIVE"] = "1"
    scripts = run_scripts or []
    led_pin = (
        read_metadata_json(CORE_METADATA_PATH).led_builtin
        if any(Path(s).name in {"led13_test.py", "all_features_test.py"} for s in scripts)
        else None
    )
    run_emulation(firmware_path=firmware, package_root=package_root, run_scripts=scripts, led_builtin_pin=led_pin)


if __name__ == "__main__":
    cli()
