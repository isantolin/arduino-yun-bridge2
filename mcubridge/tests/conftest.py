"""Pytest configuration for MCU Bridge tests."""

from __future__ import annotations
from pytest_mock import MockerFixture
from mcubridge.transport.serial import SerialTransport
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.services.runtime import BridgeService
from mcubridge.protocol.protocol import (
    DEFAULT_BAUDRATE,
    DEFAULT_CLOUD_PORT,
    DEFAULT_PROCESS_TIMEOUT,
    DEFAULT_RECONNECT_DELAY,
    DEFAULT_SAFE_BAUDRATE,
    DEFAULT_STATUS_INTERVAL,
)
from mcubridge.protocol import protocol

import gc
import logging
import os
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import mcubridge.config.common
import mcubridge.protocol.protocol
import mcubridge.config.settings
import mcubridge.protocol.structures
import pytest
import structlog
from hypothesis import Phase
from hypothesis import settings as hyp_settings

from hypothesis import strategies as st
from hypothesis.strategies import DrawFn
from mcubridge.config import common, settings
from mcubridge.config.logging import configure_logging
from mcubridge.config.settings import load_runtime_config
from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2

# Canonical Protobuf modules are imported directly

# Hypothesis profile registration for deterministic SIL-2 test runs
hyp_settings.register_profile(
    "dev",
    max_examples=30,
    derandomize=True,
    deadline=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink),
)
hyp_settings.register_profile(
    "ci",
    max_examples=50,
    derandomize=True,
    deadline=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink),
)
hyp_settings.register_profile(
    "fuzz",
    max_examples=200,
    derandomize=False,
    deadline=None,
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink),
)
hyp_settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "dev"))

# Setup paths for local imports and stubs (placed after all imports to satisfy E402)
_stubs_path = str(Path(__file__).parent.parent / "stubs")
if _stubs_path not in sys.path:
    sys.path.insert(0, _stubs_path)

_package_root = str(Path(__file__).resolve().parents[1])
if _package_root not in sys.path:
    sys.path.insert(0, _package_root)

# ==============================================================================
# GLOBAL TEST PATH ISOLATION PATCHING
# ==============================================================================
# This patches the default directories for both direct RuntimeConfig(...)
# calls and settings load functions (get_default_config) to ensure that each
# test case runs in its own unique, isolated /tmp directory.
# A cache is used to ensure stability (same paths) within a single test case,
# which is reset between tests by the isolate_test_paths fixture.

_test_paths: dict[str, str | None] = {
    "spool": None,
    "fs": None,
}


def get_unique_test_spool() -> str:
    if _test_paths["spool"] is None:
        _test_paths["spool"] = f"/tmp/mcubridge-test-spool-{os.getpid()}-{time.time_ns()}"
    return _test_paths["spool"]


def get_unique_test_fs() -> str:
    if _test_paths["fs"] is None:
        _test_paths["fs"] = f"/tmp/mcubridge-test-fs-{os.getpid()}-{time.time_ns()}"
    return _test_paths["fs"]


OriginalRuntimeConfig = mcubridge.protocol.structures.RuntimeConfig
original_get_default_config = mcubridge.config.common.get_default_config


class PatchedRuntimeConfig:
    def __new__(_cls: type[PatchedRuntimeConfig], *args: Any, **kwargs: Any) -> config_schema_pb2.RuntimeConfig:
        mappings = {
            "cloud_topic": "topic_prefix",
            "cloud_spool_dir": "cloud_spool_dir",
            "cloud_queue_limit": "cloud_queue_limit",
            "cloud_enabled": "cloud_enabled",
            "cloud_host": "cloud_host",
            "cloud_port": "cloud_port",
            "cloud_tls": "cloud_tls",
            "cloud_cafile": "cloud_cafile",
            "cloud_certfile": "cloud_certfile",
            "cloud_keyfile": "cloud_keyfile",
        }
        for old, new in mappings.items():
            if old in kwargs:
                kwargs[new] = kwargs.pop(old)

        defaults = original_get_default_config()
        for k, v in defaults.items():
            if k not in kwargs:
                kwargs[k] = v
        default_spool = protocol.DEFAULT_CLOUD_SPOOL_DIR
        default_fs = protocol.DEFAULT_FILE_SYSTEM_ROOT
        spool_dir = kwargs.get("cloud_spool_dir")
        if spool_dir is None or spool_dir in ("/tmp/mcubridge/spool", default_spool):
            kwargs["cloud_spool_dir"] = get_unique_test_spool()

        fs_root = kwargs.get("file_system_root")
        if fs_root is None or fs_root in ("/tmp/mcubridge", default_fs):
            kwargs["file_system_root"] = get_unique_test_fs()

        if isinstance(kwargs.get("serial_shared_secret"), str):
            kwargs["serial_shared_secret"] = kwargs["serial_shared_secret"].encode()
        # Production cloud authorization is deny-by-default (ADR-0007). Test
        # configs grant every permission unless a test passes its own
        # topic_authorization; authorization tests narrow it explicitly.
        kwargs.setdefault(
            "topic_authorization",
            config_schema_pb2.TopicAuthorization(
                **{field.name: True for field in config_schema_pb2.TopicAuthorization.DESCRIPTOR.fields}
            ),
        )
        cfg = OriginalRuntimeConfig(*args, **kwargs)
        mcubridge.protocol.structures.validate_config(cfg)
        return cfg


def patched_get_default_config() -> dict[str, Any]:
    cfg = original_get_default_config()
    cfg["cloud_spool_dir"] = get_unique_test_spool()
    cfg["file_system_root"] = get_unique_test_fs()
    return cfg


RuntimeConfig = cast(Any, PatchedRuntimeConfig)
mcubridge.protocol.structures.RuntimeConfig = cast(Any, PatchedRuntimeConfig)
mcubridge.config.settings.RuntimeConfig = cast(Any, PatchedRuntimeConfig)
mcubridge.config.common.get_default_config = patched_get_default_config
# ==============================================================================


# Configure structlog centrally for test execution
configure_logging(debug=True, console=True)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "asyncio: mark test to run on asyncio loop")


def pytest_unconfigure(config: pytest.Config) -> None:
    logging.lastResort = None


@pytest.fixture(autouse=True)
def force_gc_cleanup() -> Iterator[None]:
    """Ensure all resources are released after each test to reach zero warnings."""
    yield
    if logging.getLogger().level != logging.DEBUG:
        configure_logging(debug=True, console=True)
    gc.collect()


# [TEST FIX] Global absolute path for temporary test data.
PROJECT_ROOT = (Path(__file__).parent / ".." / "..").resolve()
TMP_TESTS_DIR = str(PROJECT_ROOT / ".tmp_tests")
Path(TMP_TESTS_DIR).mkdir(exist_ok=True, parents=True)

# [TEST FIX] Global injection is needed before any tests run to ensure Settings validation passes.
mcubridge.protocol.protocol.VOLATILE_STORAGE_PATHS = frozenset(
    list(mcubridge.protocol.protocol.VOLATILE_STORAGE_PATHS) + [TMP_TESTS_DIR, "/var/tmp", "/tmp"]
)


@pytest.fixture(autouse=True)
def isolate_test_paths() -> Iterator[None]:
    """Give each test unique file_system_root and cloud_spool_dir to prevent cross-test interference.
    [SIL-2] FLASH PROTECTION: Always use /tmp (RAMFS) or verified .tmp_tests.
    """
    # Reset path cache to generate new paths for the current test case
    _test_paths["spool"] = None
    _test_paths["fs"] = None

    original_fs = protocol.RUNTIME_CONFIG_DEFAULTS["file_system_root"]
    original_spool = protocol.RUNTIME_CONFIG_DEFAULTS["cloud_spool_dir"]

    unique_fs = get_unique_test_fs()
    unique_spool = get_unique_test_spool()

    protocol.RUNTIME_CONFIG_DEFAULTS["file_system_root"] = unique_fs
    protocol.RUNTIME_CONFIG_DEFAULTS["cloud_spool_dir"] = unique_spool

    Path(unique_fs).mkdir(exist_ok=True, parents=True)
    Path(unique_spool).mkdir(exist_ok=True, parents=True)

    yield

    try:
        if Path(unique_fs).exists():
            shutil.rmtree(unique_fs)
        if Path(unique_spool).exists():
            shutil.rmtree(unique_spool)
    except OSError as e:
        structlog.get_logger("mcubridge.tests").warning("Teardown path cleanup notice", error=str(e))

    protocol.RUNTIME_CONFIG_DEFAULTS["file_system_root"] = original_fs
    protocol.RUNTIME_CONFIG_DEFAULTS["cloud_spool_dir"] = original_spool


@pytest.fixture(autouse=True)
def reset_logging_handlers() -> Iterator[None]:
    """Close and remove all logging handlers after each test to prevent ResourceWarnings."""
    yield
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()
    logging.lastResort = None


def _remove_persistent_test_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return

    try:
        Path(path).unlink()
    except FileNotFoundError:
        structlog.get_logger("mcubridge.tests").debug("File not found during cleanup", path=str(path))
    except IsADirectoryError:
        shutil.rmtree(path, ignore_errors=True)
    except OSError as e:
        structlog.get_logger("mcubridge.tests").warning("Persistent path cleanup notice", path=str(path), error=str(e))


@pytest.fixture(autouse=True)
def isolate_persistent_runtime_paths() -> Iterator[None]:
    shared_paths = (
        Path(TMP_TESTS_DIR) / "yun_files/console",
        Path(TMP_TESTS_DIR) / "yun_files/mailbox_out",
        Path(TMP_TESTS_DIR) / "yun_files/mailbox_in",
        Path(TMP_TESTS_DIR) / "yun_files",
        Path(TMP_TESTS_DIR) / "mcubridge",
        Path(TMP_TESTS_DIR) / "mcubridge-tests-spool",
        Path(TMP_TESTS_DIR) / "spool_v3",
    )
    for path in shared_paths:
        _remove_persistent_test_path(path)
    yield
    for path in shared_paths:
        _remove_persistent_test_path(path)


@pytest.fixture(autouse=True)
def default_serial_secret(mocker: MockerFixture) -> None:
    """Ensure load_runtime_config() sees a secure serial secret by default."""
    mocker.patch.object(
        settings,
        "get_uci_config",
        return_value={
            **common.get_default_config(),
            "serial_shared_secret": "s_e_c_r_e_t_mock",
        },
    )


@pytest.fixture
def runtime_config() -> config_schema_pb2.RuntimeConfig:
    return RuntimeConfig(
        serial_port="/dev/null",
        serial_baud=DEFAULT_BAUDRATE,
        serial_safe_baud=DEFAULT_SAFE_BAUDRATE,
        cloud_host="localhost",
        cloud_port=DEFAULT_CLOUD_PORT,
        cloud_tls=True,
        cloud_cafile=str(Path(TMP_TESTS_DIR) / "test-ca.pem"),
        cloud_certfile=None,
        cloud_keyfile=None,
        topic_prefix=protocol.CLOUD_DEFAULT_TOPIC_PREFIX,
        allowed_commands=(),
        file_system_root=get_unique_test_fs(),
        process_timeout=DEFAULT_PROCESS_TIMEOUT,
        cloud_queue_limit=8,
        reconnect_delay=DEFAULT_RECONNECT_DELAY,
        status_interval=DEFAULT_STATUS_INTERVAL,
        debug=False,
        console_queue_limit_bytes=64,
        mailbox_queue_limit=2,
        mailbox_queue_bytes_limit=32,
        serial_retry_timeout=0.05,
        serial_response_timeout=0.1,
        serial_retry_attempts=1,
        serial_shared_secret=b"s_e_c_r_e_t_mock",
        cloud_spool_dir=get_unique_test_spool(),
        allow_non_tmp_paths=True,
    )


@pytest.fixture
def runtime_state(runtime_config: config_schema_pb2.RuntimeConfig) -> Iterator[RuntimeState]:
    """Provide a RuntimeState instance with proper cleanup."""
    state = create_runtime_state(runtime_config)
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    try:
        yield state
    finally:
        state.cleanup()


@pytest.fixture
def real_config() -> config_schema_pb2.RuntimeConfig:
    raw = settings.get_default_config()
    raw["serial_shared_secret"] = b"abcd1234"
    raw["serial_retry_timeout"] = 1.0
    raw["serial_response_timeout"] = 2.0
    raw["serial_handshake_fatal_failures"] = 15
    raw["process_max_concurrent"] = 4
    raw["allow_non_tmp_paths"] = True

    raw["cloud_spool_dir"] = protocol.DEFAULT_CLOUD_SPOOL_DIR
    raw["file_system_root"] = protocol.DEFAULT_FILE_SYSTEM_ROOT

    return load_runtime_config(raw)


@pytest.fixture
def service_stack(
    runtime_config: config_schema_pb2.RuntimeConfig,
) -> Iterator[tuple[BridgeService, RuntimeState, SerialTransport]]:
    """Provide a complete service stack (Service, State, Serial) for integration testing."""
    state = create_runtime_state(runtime_config)
    serial = SerialTransport(runtime_config, state, None)
    service = BridgeService(runtime_config, state, serial)
    serial.service = service
    try:
        yield service, state, serial
    finally:
        service.cleanup()
        state.cleanup()


@pytest.fixture
def mock_serial() -> AsyncMock:
    """Provide an AsyncMock for serial transport/device in unit tests."""
    mock = AsyncMock()
    mock.invoke_rpc = AsyncMock(return_value=True)
    mock.send_console = AsyncMock(return_value=True)
    mock.read_mcu_pigweed_metrics = AsyncMock(return_value={})
    mock.rpc_channel = MagicMock()
    mock.rpc_channel.method.side_effect = str
    mock.rpcs = MagicMock()
    mock.write = AsyncMock()
    mock.drain = AsyncMock()
    mock.close = AsyncMock()
    mock.is_open = True
    return mock


@pytest.fixture
def mock_bridge_service(
    runtime_config: config_schema_pb2.RuntimeConfig, runtime_state: RuntimeState, mock_serial: AsyncMock
) -> Iterator[BridgeService]:
    """Provide an isolated BridgeService instance with mocked serial transport."""
    service = BridgeService(runtime_config, runtime_state, mock_serial)
    try:
        yield service
    finally:
        service.cleanup()


@pytest.fixture
def mock_daemon_env(mocker: MockerFixture, runtime_config: config_schema_pb2.RuntimeConfig) -> dict[str, Any]:
    """Reusable fixture for daemon bootstrap isolation."""
    mock_load = mocker.patch("mcubridge.daemon.load_runtime_config", return_value=runtime_config)
    mock_verify = mocker.patch("mcubridge.daemon.verify_crypto_integrity")
    mock_logging = mocker.patch("mcubridge.daemon.configure_logging")
    mock_runner_instance = MagicMock()
    mock_runner_instance.__enter__.return_value = mock_runner_instance
    mock_runner = mocker.patch("mcubridge.daemon.asyncio.Runner", return_value=mock_runner_instance)
    return {
        "load_config": mock_load,
        "verify_crypto": mock_verify,
        "configure_logging": mock_logging,
        "runner": mock_runner,
        "runner_instance": mock_runner_instance,
    }


@st.composite
def st_cloud_queued_publish(
    draw: DrawFn,
    min_payload_size: int = 0,
    max_payload_size: int = 1024,
) -> cloud_gateway_pb2.CloudQueuedPublish:
    """Canonical Hypothesis strategy for generating valid Protobuf CloudQueuedPublish instances."""
    topic = draw(st.text(min_size=1, max_size=64))
    payload = draw(st.binary(min_size=min_payload_size, max_size=max_payload_size))
    return cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=topic,
        payload=payload,
    )


@st.composite
def st_runtime_config(draw: DrawFn) -> config_schema_pb2.RuntimeConfig:
    """Canonical Hypothesis strategy for generating valid RuntimeConfig instances."""
    baud = draw(st.sampled_from([9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600]))
    port = draw(st.integers(min_value=1024, max_value=65535))
    prefix = draw(st.from_regex(r"^[a-z0-9_-]{1,16}$", fullmatch=True))
    secret = draw(st.binary(min_size=16, max_size=32))
    return RuntimeConfig(
        topic_prefix=prefix,
        serial_port="/dev/test",
        serial_baud=baud,
        cloud_port=port,
        serial_shared_secret=secret,
        allow_non_tmp_paths=True,
    )


@st.composite
def st_pin_mode(draw: DrawFn) -> mcu_wire_pb2.PinMode:
    """Canonical Hypothesis strategy for generating PinMode messages."""
    pin = draw(st.integers(min_value=0, max_value=64))
    mode = draw(
        st.sampled_from([config_schema_pb2.PIN_INPUT, config_schema_pb2.PIN_OUTPUT, config_schema_pb2.PIN_INPUT_PULLUP])
    )
    return mcu_wire_pb2.PinMode(pin=pin, mode=mode)


@st.composite
def st_digital_write(draw: DrawFn) -> mcu_wire_pb2.DigitalWrite:
    """Canonical Hypothesis strategy for generating DigitalWrite messages."""
    pin = draw(st.integers(min_value=0, max_value=64))
    value = draw(st.sampled_from([0, 1]))
    return mcu_wire_pb2.DigitalWrite(pin=pin, value=value)


@st.composite
def st_analog_write(draw: DrawFn) -> mcu_wire_pb2.AnalogWrite:
    """Canonical Hypothesis strategy for generating AnalogWrite messages."""
    pin = draw(st.integers(min_value=0, max_value=64))
    value = draw(st.integers(min_value=0, max_value=255))
    return mcu_wire_pb2.AnalogWrite(pin=pin, value=value)


@st.composite
def st_pin_read(draw: DrawFn) -> mcu_wire_pb2.PinRead:
    """Canonical Hypothesis strategy for generating PinRead messages."""
    pin = draw(st.integers(min_value=0, max_value=64))
    return mcu_wire_pb2.PinRead(pin=pin)


@st.composite
def st_datastore_put(draw: DrawFn) -> mcu_wire_pb2.DatastorePut:
    """Canonical Hypothesis strategy for generating DatastorePut messages."""
    key = draw(st.from_regex(r"^[a-zA-Z0-9_\-\.]{1,32}$", fullmatch=True))
    value = draw(st.binary(min_size=0, max_size=256))
    return mcu_wire_pb2.DatastorePut(key=key, value=value)


@st.composite
def st_datastore_get(draw: DrawFn) -> mcu_wire_pb2.DatastoreGet:
    """Canonical Hypothesis strategy for generating DatastoreGet messages."""
    key = draw(st.from_regex(r"^[a-zA-Z0-9_\-\.]{1,32}$", fullmatch=True))
    return mcu_wire_pb2.DatastoreGet(key=key)


@st.composite
def st_mailbox_push(draw: DrawFn) -> mcu_wire_pb2.MailboxPush:
    """Canonical Hypothesis strategy for generating MailboxPush messages."""
    data = draw(st.binary(min_size=0, max_size=256))
    return mcu_wire_pb2.MailboxPush(data=data)


@st.composite
def st_file_upload(draw: DrawFn) -> mcu_wire_pb2.FileUpload:
    """Canonical Hypothesis strategy for generating FileUpload messages."""
    name = draw(st.from_regex(r"^[a-zA-Z0-9_\-\.]{1,16}$", fullmatch=True))
    size = draw(st.integers(min_value=1, max_value=262144))
    return mcu_wire_pb2.FileUpload(path=f"logs/{name}", size=size)


@st.composite
def st_spi_transfer(draw: DrawFn) -> mcu_wire_pb2.SpiTransfer:
    """Canonical Hypothesis strategy for generating SpiTransfer messages."""
    data = draw(st.binary(min_size=1, max_size=64))
    return mcu_wire_pb2.SpiTransfer(data=data)


# ==============================================================================
# CANONICAL HYPOTHESIS TYPE STRATEGY REGISTRATIONS [SIL-2]
# ==============================================================================
st.register_type_strategy(mcu_wire_pb2.PinMode, st_pin_mode())
st.register_type_strategy(mcu_wire_pb2.DigitalWrite, st_digital_write())
st.register_type_strategy(mcu_wire_pb2.AnalogWrite, st_analog_write())
st.register_type_strategy(mcu_wire_pb2.PinRead, st_pin_read())
st.register_type_strategy(mcu_wire_pb2.DatastorePut, st_datastore_put())
st.register_type_strategy(mcu_wire_pb2.DatastoreGet, st_datastore_get())
st.register_type_strategy(mcu_wire_pb2.MailboxPush, st_mailbox_push())
st.register_type_strategy(mcu_wire_pb2.FileUpload, st_file_upload())
st.register_type_strategy(mcu_wire_pb2.SpiTransfer, st_spi_transfer())
st.register_type_strategy(cloud_gateway_pb2.CloudQueuedPublish, st_cloud_queued_publish())
st.register_type_strategy(config_schema_pb2.RuntimeConfig, st_runtime_config())


def make_test_config(
    *,
    isolated_dirs: bool = False,
    serial_shared_secret: bytes = b"testsharedsecret",
    allowed_commands: tuple[str, ...] = ("echo", "ls"),
    **overrides: Any,
) -> config_schema_pb2.RuntimeConfig:
    """Build a canonical RuntimeConfig for unit tests with optional isolated tmp dirs."""
    kwargs: dict[str, Any] = {
        "allowed_commands": allowed_commands,
        "serial_shared_secret": serial_shared_secret,
        "allow_non_tmp_paths": True,
    }
    if isolated_dirs:
        suffix = f"{os.getpid()}-{time.time_ns()}"
        kwargs["file_system_root"] = f".tmp_tests/mcubridge-test-fs-{suffix}"
        kwargs["cloud_spool_dir"] = f".tmp_tests/mcubridge-test-spool-{suffix}"
    kwargs.update(overrides)
    return RuntimeConfig(**kwargs)


@pytest.fixture
def mock_config() -> config_schema_pb2.RuntimeConfig:
    return make_test_config()


@pytest.fixture
def mock_state(mock_config: config_schema_pb2.RuntimeConfig) -> RuntimeState:
    return create_runtime_state(mock_config)


def write_board_metadata(
    output_dir: Path,
    fqbn: str,
    *,
    mcu: str,
    frequency_hz: int,
    led_builtin: int = 13,
    digital_pins: int = 14,
    analog_inputs: int = 6,
    spi_ss: int = 10,
    spi_mosi: int = 11,
    spi_miso: int = 12,
    spi_sck: int = 13,
    i2c_sda: int = 18,
    i2c_scl: int = 19,
) -> None:
    """Write a synthetic arduino_core_metadata.json file for emulator runner tests."""
    from tools.arduino_core_metadata import ArduinoCoreMetadata, write_metadata_json

    write_metadata_json(
        ArduinoCoreMetadata(
            fqbn=fqbn,
            mcu=mcu,
            frequency_hz=frequency_hz,
            led_builtin=led_builtin,
            digital_pins=digital_pins,
            analog_inputs=analog_inputs,
            spi_ss=spi_ss,
            spi_mosi=spi_mosi,
            spi_miso=spi_miso,
            spi_sck=spi_sck,
            i2c_sda=i2c_sda,
            i2c_scl=i2c_scl,
        ),
        output_dir / "arduino_core_metadata.json",
    )
