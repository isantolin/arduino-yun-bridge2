import types
from unittest.mock import MagicMock

from hypothesis import given, strategies as st

from mcubridge.config import common
from mcubridge.protocol import protocol


def test_get_default_config_matches_constants() -> None:
    config = common.get_default_config()

    assert config["cloud_host"] == protocol.DEFAULT_CLOUD_HOST
    assert config["cloud_port"] == protocol.DEFAULT_CLOUD_PORT
    assert config["serial_port"] == protocol.DEFAULT_SERIAL_PORT
    assert config["serial_baud"] == protocol.DEFAULT_BAUDRATE
    assert config["serial_retry_attempts"] == protocol.DEFAULT_SERIAL_RETRY_ATTEMPTS
    assert config["serial_retry_timeout"] == protocol.DEFAULT_SERIAL_RETRY_TIMEOUT
    assert config["serial_response_timeout"] == protocol.DEFAULT_SERIAL_RESPONSE_TIMEOUT


@given(
    serial_port=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-", min_size=1, max_size=16),
    cloud_port=st.integers(min_value=1, max_value=65535),
    queue_limit=st.integers(min_value=1, max_value=1000),
)
def test_get_uci_config_preserves_types(serial_port: str, cloud_port: int, queue_limit: int) -> None:
    payload = {
        ".name": "general",
        ".type": "mcubridge",
        "serial_port": serial_port,
        "cloud_host": "127.0.0.1",
        "cloud_port": cloud_port,
        "allowed_commands": ("ls", "echo"),
        "cloud_queue_limit": queue_limit,
    }

    mock_cursor = MagicMock()
    mock_cursor.__enter__.return_value = mock_cursor
    mock_cursor.get_all.return_value = payload

    module = types.SimpleNamespace(
        Uci=MagicMock(return_value=mock_cursor),
        UciException=RuntimeError,
    )

    config = common.get_uci_config(uci_module=module)

    assert config["serial_port"] == serial_port
    assert config["cloud_port"] == cloud_port
    assert config["allowed_commands"] == ("ls", "echo")
    assert config["cloud_queue_limit"] == queue_limit


def test_get_uci_config_falls_back_on_errors() -> None:
    mock_cursor = MagicMock()
    mock_cursor.__enter__.return_value = mock_cursor
    mock_cursor.get_all.side_effect = OSError("boom")

    module = types.SimpleNamespace(
        UCI=MagicMock(return_value=mock_cursor),
        UciException=OSError,
    )

    config = common.get_uci_config(uci_module=module)
    assert config == common.get_default_config()
