"""Tests for RuntimeConfig loader and utility functions."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mcubridge.config import common, settings
from mcubridge.protocol import config_schema_pb2, protocol
from mcubridge.protocol.structures import validate_config
from pytest_mock import MockerFixture
import logging
from collections.abc import Callable
from unittest.mock import MagicMock
from mcubridge.config.logging import configure_logging, hexdump_processor
from mcubridge.config.settings import (
    RuntimeConfig,
    get_config_source,
    load_runtime_config,
)
from mcubridge.protocol import config_schema_pb2 as pb


def test_load_runtime_config_applies_env_and_defaults() -> None:
    raw_config = {
        "serial_port": "/dev/custom",
        "serial_baud": 57600,
        "serial_safe_baud": 9600,
        "cloud_host": "broker",
        "cloud_port": 321,
        "cloud_tls": True,
        "cloud_cafile": " /etc/cafile ",
        "cloud_certfile": " ",
        "cloud_keyfile": "",
        "topic_prefix": " custom/topic ",
        "allowed_commands": "  ls  ECHO ls  ",
        "file_system_root": "/data",
        "allow_non_tmp_paths": True,
        "process_timeout": 60,
        "cloud_queue_limit": 1,
        "reconnect_delay": 7,
        "status_interval": 5,
        "console_queue_limit_bytes": 4096,
        "mailbox_queue_limit": 3,
        "mailbox_queue_bytes_limit": 512,
        "serial_retry_timeout": 0.5,
        "serial_response_timeout": 1.5,
        "serial_retry_attempts": 1,
        "serial_shared_secret": " envsecret ",
        "watchdog_enabled": True,
        "watchdog_interval": 0.5,
    }

    config = settings.load_runtime_config(raw_loader=lambda: (raw_config, "test"))
    expected = {
        "serial_port": "/dev/custom",
        "serial_baud": 57600,
        "cloud_host": "broker",
        "cloud_port": 321,
        "cloud_tls": True,
        "cloud_cafile": "/etc/cafile",
        "cloud_certfile": "",
        "cloud_keyfile": "",
        "topic_prefix": "custom/topic",
        "allowed_commands": ["ECHO", "ls"],
        "file_system_root": "/data",
        "process_timeout": 60,
        "cloud_queue_limit": 1,
        "reconnect_delay": 7,
        "status_interval": 5,
        "console_queue_limit_bytes": 4096,
        "mailbox_queue_limit": 3,
        "mailbox_queue_bytes_limit": 512,
        "serial_retry_timeout": 0.5,
        "serial_response_timeout": 1.5,
        "serial_retry_attempts": 1,
        "serial_shared_secret": b"envsecret",
        "watchdog_enabled": True,
        "watchdog_interval": 0.5,
    }
    actual = {attr: getattr(config, attr) for attr in expected}
    assert actual == expected


def test_load_runtime_config_intervals() -> None:
    raw_config = {
        "bridge_summary_interval": 10.5,
        "bridge_handshake_interval": 20.0,
    }
    config = settings.load_runtime_config(raw_loader=lambda: (raw_config, "test"))
    assert config.bridge_summary_interval == 10.5
    assert config.bridge_handshake_interval == 20.0


def test_load_runtime_config_rejects_non_tmp_paths_when_disabled() -> None:
    raw_config = {
        "cloud_spool_dir": "/var/spool/mcu",
        "file_system_root": "/tmp/mcu-files",
        "allow_non_tmp_paths": False,
    }
    with pytest.raises(ValueError, match="must be in volatile storage"):
        settings.load_runtime_config(raw_loader=lambda: (raw_config, "test"))


def test_load_runtime_config_prefers_uci_config() -> None:
    raw_config = {"serial_port": "/dev/uci"}
    config = settings.load_runtime_config(raw_loader=lambda: (raw_config, "uci"))
    assert config.serial_port == "/dev/uci"


def test_load_runtime_config_falls_back_to_defaults() -> None:
    def _uci_failure() -> dict[str, Any]:
        raise OSError("uci unavailable")

    config = settings.load_runtime_config(uci_getter=_uci_failure)
    from mcubridge.protocol import protocol

    assert config.serial_port == protocol.DEFAULT_SERIAL_PORT


def test_get_uci_config_flattens_nested_structures() -> None:
    raw, _ = settings.load_raw_config(
        uci_getter=lambda: {
            "allowed_commands": ["ls", "uptime"],
            "topic_prefix": "br",
        }
    )
    assert raw["allowed_commands"] == ["ls", "uptime"]


def test_get_uci_config_handles_value_wrappers() -> None:
    config = settings.load_runtime_config(uci_getter=lambda: {"debug": True})
    assert config.debug


def test_load_runtime_config_parses_watchdog() -> None:
    raw_config = common.get_default_config()
    raw_config.update(
        {
            "serial_port": "/dev/ttyS1",
            "serial_baud": protocol.DEFAULT_BAUDRATE,
            "serial_safe_baud": protocol.DEFAULT_SAFE_BAUDRATE,
            "cloud_host": "broker",
            "cloud_port": 8883,
            "cloud_tls": True,
            "cloud_cafile": "/etc/ca.pem",
            "topic_prefix": "br",
            "allowed_commands": "uptime",
            "file_system_root": "/tmp/tests",
            "process_timeout": 10,
            "serial_shared_secret": " s_e_c_r_e_t_mock ",
            "watchdog_enabled": True,
            "watchdog_interval": 0.5,
        }
    )

    config = settings.load_runtime_config(raw_loader=lambda: (raw_config, "test"))
    assert config.watchdog_enabled
    assert config.watchdog_interval == 0.5


def test_settings_load_raw_config_empty_uci() -> None:
    empty_uci: dict[str, Any] = {}
    cfg_dict, source = settings.load_raw_config(uci_getter=lambda: empty_uci)
    assert source == "defaults"
    assert "serial_port" in cfg_dict


def test_settings_load_runtime_config_unknown_override() -> None:
    data = {"serial_port": "/dev/ttyACM0"}
    cfg = settings.load_runtime_config(
        overrides={"nonexistent_override_key": "ignored", "serial_baud": 230400},
        raw_loader=lambda: (data, "test"),
    )
    assert cfg.serial_baud == 230400


@given(
    cloud_en=st.sampled_from(["1", "true", "yes", "on", True]),
    wd_en=st.sampled_from(["0", "false", "no", "off", False]),
    baud=st.sampled_from(["9600", "115200", 9600, 115200]),
    interval=st.floats(min_value=0.5, max_value=60.0),
    secret_str=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=32),
)
def test_settings_normalize_config_property(
    cloud_en: Any, wd_en: Any, baud: Any, interval: float, secret_str: str
) -> None:
    norm, secret = settings.normalize_config_dict(
        {
            "cloud_enabled": cloud_en,
            "cloud_tls": cloud_en,
            "watchdog_enabled": wd_en,
            "serial_baud": baud,
            "bridge_summary_interval": interval,
            "topic_prefix": "br",
            "serial_shared_secret": secret_str,
            "allowed_commands": "cat ls",
            "cloud_allow_datastore": cloud_en,
            "unknown_extra_key": "val",
        }
    )
    assert norm["cloud_enabled"] is True
    assert norm["cloud_tls"] is True
    assert norm["watchdog_enabled"] is False
    assert norm["serial_baud"] == baud
    assert norm["bridge_summary_interval"] == interval
    assert norm["topic_prefix"] == "br"
    assert secret == secret_str.encode()
    assert norm["allowed_commands"] == ["cat", "ls"]
    assert norm["topic_authorization"]["datastore_get"] is True
    assert norm["topic_authorization"]["datastore_put"] is True
    assert norm["unknown_extra_key"] == "val"

    _, secret_none = settings.normalize_config_dict({"serial_shared_secret": None})
    assert secret_none is None


def test_logging_discover_syslog_and_none(runtime_config: settings.RuntimeConfig, mocker: MockerFixture) -> None:
    from pathlib import Path

    from mcubridge.config.logging import configure_logging

    def _mock_exists(path_obj: Path) -> bool:
        return str(path_obj) == "/var/run/log"

    try:
        mocker.patch.dict("os.environ", {}, clear=True)
        mocker.patch.object(Path, "exists", _mock_exists)
        mock_syslog = mocker.patch("mcubridge.config.logging.SysLogHandler")
        configure_logging(runtime_config)
        assert mock_syslog.called

        mocker.patch.object(Path, "exists", return_value=False)
        configure_logging(runtime_config)
    finally:
        configure_logging(debug=True, console=True)


def test_uci_edge_branches() -> None:
    # 1. Test when native uci module import fails (ImportError in host environment)
    result = common.get_uci_config()
    assert result == common.get_default_config()

    # 2. Test when injected uci module lacks Uci/UCI class
    dummy_module = object()
    assert common.get_uci_config(uci_module=dummy_module) == common.get_default_config()


def test_config_settings_and_logging_branches(runtime_config: settings.RuntimeConfig, mocker: MockerFixture) -> None:
    from pathlib import Path
    from mcubridge.config.logging import configure_logging

    cfg_json = settings.load_runtime_config(
        raw_loader=lambda: ({"serial_port": "/dev/ttyS0", "serial_shared_secret": b"secret_bytes_123"}, "test")
    )
    assert cfg_json.serial_shared_secret == b"secret_bytes_123"

    cfg_overrides = settings.load_runtime_config(
        raw_loader=lambda: ({"serial_port": "/dev/ttyS0"}, "test"),
        overrides={"serial_shared_secret": b"overridden_secret"},
    )
    assert cfg_overrides.serial_shared_secret == b"overridden_secret"

    try:
        mocker.patch.object(Path, "exists", return_value=True)
        mocker.patch("mcubridge.config.logging.SysLogHandler", side_effect=OSError("syslog unavailable"))
        configure_logging(runtime_config, console=False)
    finally:
        configure_logging(debug=True, console=True)


def test_load_runtime_config_without_secret_requires_insecure_opt_in() -> None:
    with pytest.raises(ValueError, match="allow_insecure_link"):
        settings.load_runtime_config(
            raw_loader=lambda: ({"serial_port": "/dev/ttyS0", "serial_shared_secret": None}, "test")
        )

    config = settings.load_runtime_config(
        raw_loader=lambda: (
            {"serial_port": "/dev/ttyS0", "serial_shared_secret": None, "allow_insecure_link": True},
            "test",
        )
    )
    assert config.serial_shared_secret == b""
    assert config.allow_insecure_link is True


def test_validate_config_keeps_empty_cloud_authorization_denied(
    runtime_config: config_schema_pb2.RuntimeConfig,
) -> None:
    """ADR-0007: validation no longer turns an empty topic_authorization into "allow all"."""
    runtime_config.ClearField("topic_authorization")
    runtime_config.cloud_enabled = True
    validate_config(runtime_config)
    granted = [
        f.name
        for f in runtime_config.topic_authorization.DESCRIPTOR.fields
        if getattr(runtime_config.topic_authorization, f.name)
    ]
    assert granted == []


# --- Consolidated from test_config_exhaustive.py ---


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


def test_normalize_config_dict_exact_auth_overrides_prefix_regardless_of_order() -> None:
    norm, _ = settings.normalize_config_dict(
        {
            "cloud_allow_file_write": False,
            "cloud_allow_file": True,
        }
    )
    assert norm["topic_authorization"]["file_write"] is False
    assert norm["topic_authorization"]["file_read"] is True
    assert norm["topic_authorization"]["file_remove"] is True


def test_get_ssl_context_enforces_tls_1_3() -> None:
    import ssl
    from mcubridge.protocol.structures import get_ssl_context

    cfg = RuntimeConfig(cloud_tls=True, cloud_tls_insecure=False)
    ctx = get_ssl_context(cfg)
    assert ctx is not None
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
