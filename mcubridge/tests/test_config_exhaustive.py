"""Exhaustive tests for mcubridge.config.logging and mcubridge.config.settings modules. [SIL-2]"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, strategies as st
import pytest
from mcubridge.config import settings
from mcubridge.config.logging import configure_logging, hexdump_processor
from mcubridge.config.settings import (
    RuntimeConfig,
    get_config_source,
    load_runtime_config,
)
from mcubridge.protocol import config_schema_pb2 as pb
from pytest_mock import MockerFixture

# =============================================================================
# 1. Tests for mcubridge.config.logging
# =============================================================================


@given(raw=st.binary(max_size=32), text=st.text(max_size=24))
def test_hexdump_processor_bytes(raw: bytes, text: str) -> None:
    expected = "[" + " ".join(f"{b:02X}" for b in raw) + "]"
    event_dict = {
        "payload": raw,
        "bytearray": bytearray(raw),
        "memoryview": memoryview(raw),
        "text": text,
    }
    processed = hexdump_processor(None, "event", event_dict)
    assert processed["payload"] == expected
    assert processed["bytearray"] == expected
    assert processed["memoryview"] == expected
    assert processed["text"] == text


def test_configure_logging_debug_and_console() -> None:
    try:
        configure_logging(debug=True, console=True)
        assert logging.getLogger().level == logging.DEBUG
        configure_logging(debug=False, console=False)
        assert logging.getLogger().level == logging.INFO
    finally:
        configure_logging(debug=True, console=True)


def test_configure_logging_env_debug(mocker: MockerFixture) -> None:
    try:
        mocker.patch.dict("os.environ", {"MCUBRIDGE_DEBUG": "1"})
        configure_logging()
        assert logging.getLogger().level == logging.DEBUG
        mocker.patch.dict("os.environ", {"MCUBRIDGE_DEBUG": "0"})
        configure_logging()
        assert logging.getLogger().level == logging.INFO
    finally:
        configure_logging(debug=True, console=True)


def test_configure_logging_stream_override(mocker: MockerFixture) -> None:
    try:
        cfg = pb.RuntimeConfig(debug=True)
        mocker.patch.dict("os.environ", {"MCUBRIDGE_LOG_STREAM": "1"})
        configure_logging(cfg)
        assert logging.getLogger().level == logging.DEBUG
    finally:
        configure_logging(debug=True, console=True)


def test_configure_logging_syslog_paths(mocker: MockerFixture) -> None:
    try:
        cfg = pb.RuntimeConfig(debug=False)
        # /dev/log
        mocker.patch.dict("os.environ", {}, clear=True)
        mocker.patch("pathlib.Path.exists", side_effect=lambda: True)
        mock_handler = MagicMock()
        mock_handler.level = 0
        mock_syslog = mocker.patch("mcubridge.config.logging.SysLogHandler", return_value=mock_handler)
        configure_logging(cfg)
        assert mock_syslog.called

        # /var/run/log
        def exists_var_run(self_path: Any) -> bool:
            return str(self_path) == "/var/run/log"

        mocker.patch.dict("os.environ", {}, clear=True)
        mocker.patch("pathlib.Path.exists", exists_var_run)
        mock_handler2 = MagicMock()
        mock_handler2.level = 0
        mock_syslog2 = mocker.patch("mcubridge.config.logging.SysLogHandler", return_value=mock_handler2)
        configure_logging()
        assert mock_syslog2.called

        # No syslog
        mocker.patch.dict("os.environ", {}, clear=True)
        mocker.patch("pathlib.Path.exists", return_value=False)
        configure_logging()
        assert any(isinstance(h, logging.StreamHandler) for h in logging.getLogger().handlers)
    finally:
        configure_logging(debug=True, console=True)


# =============================================================================
# 2. Tests for mcubridge.config.settings
# =============================================================================


def test_runtime_config_factory() -> None:
    res = RuntimeConfig(topic_prefix="test")
    assert res.topic_prefix == "test"

    res2 = RuntimeConfig(serial_shared_secret=b"my_secret")
    assert res2.serial_shared_secret == b"my_secret"


def test_get_config_source() -> None:
    load_runtime_config()
    assert get_config_source() in ("uci", "defaults", "cli")


@given(
    truthy=st.sampled_from([True, "yes", "1", "true", "on"]),
    falsy=st.sampled_from([False, 0, "off", "0", "false", "no"]),
    seg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12),
    cmds=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8), min_size=1, max_size=4),
)
def test_coerce_value(truthy: Any, falsy: Any, seg: str, cmds: list[str]) -> None:
    coerce_bool: Callable[[Any], bool] = settings.coerce_bool
    coerce_path: Callable[[Any], str] = settings.coerce_path
    coerce_commands: Callable[[Any], list[str]] = settings.coerce_commands

    assert coerce_bool(truthy) is True
    assert coerce_bool(falsy) is False
    assert coerce_path(f"  /tmp//{seg}  ") == f"/tmp/{seg}"
    assert coerce_commands(" ".join(cmds)) == cmds
    assert coerce_commands(cmds) == cmds
    assert coerce_commands(123) == ["123"]


@given(
    scheme=st.sampled_from(["tcp", "wifi", "socket"]),
    port=st.integers(min_value=1, max_value=65535),
    secret_str=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=8, max_size=24),
)
def test_normalize_config_dict(scheme: str, port: int, secret_str: str) -> None:
    normalize_dict: Callable[[dict[str, Any]], tuple[dict[str, Any], bytes | None]] = settings.normalize_config_dict
    serial_url = f"{scheme}://127.0.0.1:{port}"
    norm, secret = normalize_dict(
        {
            "serial_shared_secret": secret_str,
            "serial_port": serial_url,
            "cloud_enabled": "1",
            "cloud_tls": "true",
            "watchdog_enabled": "0",
            "watchdog_interval": "1.5",
            "allowed_commands": "reboot ls",
            "topic_authorization": {"datastore_get": True, "datastore_put": "true"},
        }
    )
    assert secret == secret_str.encode("utf-8")
    assert norm["serial_port"] == serial_url
    assert norm["cloud_enabled"] is True
    assert norm["cloud_tls"] is True
    assert norm["watchdog_enabled"] is False
    assert norm["watchdog_interval"] == "1.5"
    assert norm["allowed_commands"] == ["reboot", "ls"]
    assert norm["topic_authorization"]["datastore_get"] is True
    assert norm["topic_authorization"]["datastore_put"] == "true"


def test_load_runtime_config_uci_error_fallback(mocker: MockerFixture) -> None:
    mocker.patch("mcubridge.config.settings.get_uci_config", side_effect=OSError("UCI locked"))
    cfg = load_runtime_config()
    assert cfg.topic_prefix == "br"
    assert get_config_source() == "defaults"


def test_load_runtime_config_with_overrides() -> None:
    overrides = {
        "topic_prefix": "custom_prefix",
        "allowed_commands": "cat ls grep",
        "cloud_allow_digital_read": "1",
    }
    cfg = load_runtime_config(overrides=overrides)
    assert cfg.topic_prefix == "custom_prefix"
    assert get_config_source() == "cli"
    assert cfg.topic_authorization.digital_read is True


def test_load_runtime_config_uci_invalid_fatal() -> None:
    with pytest.raises(RuntimeError, match="Invalid system configuration"):
        load_runtime_config(raw_loader=lambda: ({"topic_prefix": ""}, "uci"))


def test_load_runtime_config_cli_invalid_fatal() -> None:
    with pytest.raises(ValueError, match="topic_prefix: value length must be at least 1"):
        load_runtime_config(overrides={"topic_prefix": ""})
