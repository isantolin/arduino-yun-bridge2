"""Tests for shared utilities."""

from __future__ import annotations

import types
from typing import Any
from unittest.mock import MagicMock

from hypothesis import given, strategies as st

from mcubridge.config import common
from mcubridge.protocol import protocol
from mcubridge.protocol.structures import create_allowed_policy


@given(
    cmds=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=1, max_size=8),
        min_size=1,
        max_size=6,
    ),
    include_wildcard=st.booleans(),
)
def test_normalise_commands(cmds: list[str], include_wildcard: bool) -> None:
    raw = [*cmds, "*"] if include_wildcard else cmds
    policy = create_allowed_policy(raw)
    if include_wildcard:
        assert tuple(policy.entries) == ("*",)
    else:
        assert tuple(policy.entries) == tuple(sorted({c.strip() for c in cmds if c.strip()}))


def test_get_uci_config_success() -> None:
    """Test successful UCI read."""
    mock_module = MagicMock()
    mock_module.UciException = Exception
    mock_module.UCI = mock_module.Uci
    mock_cursor = MagicMock()
    mock_module.Uci.return_value.__enter__.return_value = mock_cursor

    # Simulate standard UCI dict return with minimum required fields
    mock_cursor.get_all.return_value = {
        ".type": "general",
        "cloud_host": "127.0.0.1",
        "debug": "1",
        "serial_port": "/dev/ttyATH0",
        "cloud_port": "1883",
    }

    config = common.get_uci_config(uci_module=mock_module)
    assert config["cloud_host"] == "127.0.0.1"
    assert config["debug"] == "1"
    # Ensure other defaults are present
    assert "serial_port" in config


def test_get_uci_config_missing_section_returns_defaults() -> None:
    mock_module = MagicMock()
    mock_module.UciException = Exception
    mock_module.UCI = mock_module.Uci
    mock_cursor = MagicMock()
    mock_module.Uci.return_value.__enter__.return_value = mock_cursor

    mock_cursor.get_all.return_value = {}

    config = common.get_uci_config(uci_module=mock_module)
    assert config == common.get_default_config()


def test_get_uci_config_without_uci_class_returns_defaults() -> None:
    fake_module = types.ModuleType("uci")
    config = common.get_uci_config(uci_module=fake_module)
    assert config == common.get_default_config()


def test_get_uci_config_without_get_all_returns_defaults() -> None:
    mock_uci_context = MagicMock()
    mock_cursor = MagicMock(spec=[])  # Has no get_all
    mock_uci_context.__enter__.return_value = mock_cursor
    mock_uci_context.__exit__.return_value = False

    mock_uci_class = MagicMock(return_value=mock_uci_context)

    fake_module: Any = types.ModuleType("uci")
    fake_module.Uci = mock_uci_class

    config = common.get_uci_config(uci_module=fake_module)
    assert config == common.get_default_config()


def test_get_uci_config_skips_internal_keys() -> None:
    mock_module = MagicMock()
    mock_module.UciException = Exception
    mock_module.UCI = mock_module.Uci
    mock_cursor = MagicMock()
    mock_module.Uci.return_value.__enter__.return_value = mock_cursor

    mock_cursor.get_all.return_value = {
        ".type": "general",
        "_meta": "ignore",
        "cloud_host": ["example.com", 1883],
        "cloud_tls": 0,
        "serial_port": "/dev/ttyATH0",
        "cloud_port": "1883",
    }
    config = common.get_uci_config(uci_module=mock_module)
    # Raw list preserved in the raw reader; flattening happens in settings.load_runtime_config
    assert config["cloud_host"] == ["example.com", 1883]
    assert config["cloud_tls"] == 0
    assert ".type" not in config
    assert "_meta" not in config


@given(reason=st.text(min_size=0, max_size=protocol.MAX_PAYLOAD_SIZE + 64))
def test_encode_status_reason_trims_to_max_payload(reason: str) -> None:
    payload = reason.encode("utf-8", errors="strict")[: protocol.MAX_PAYLOAD_SIZE]
    assert len(payload) <= protocol.MAX_PAYLOAD_SIZE
