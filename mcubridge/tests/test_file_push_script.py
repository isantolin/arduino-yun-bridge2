"""Unit tests for mcubridge_file_push script (SIL-2)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, cast
from collections.abc import Callable
from unittest.mock import MagicMock

from hypothesis import given, strategies as st
import pytest

from mcubridge.transport.ubus_client import ubus_connection, unwrap_ubus_response

# Dynamically load the standalone script
_script_path = Path(__file__).resolve().parent.parent / "scripts" / "mcubridge_file_push.py"
_spec = importlib.util.spec_from_file_location("mcubridge_file_push", str(_script_path))
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load mcubridge_file_push.py")
_file_push: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_file_push)

push_file = cast(Callable[..., None], _file_push.push_file)
push_file_ubus = cast(Callable[..., bool], _file_push.push_file_ubus)
cli_main = cast(Callable[..., None], _file_push.main)


def test_ubus_client_helpers_branches() -> None:
    """Cover all branches of ubus_connection and unwrap_ubus_response."""
    with pytest.raises(RuntimeError, match="unavailable"), ubus_connection(None):
        pass

    mock_fail: Any = MagicMock()
    mock_fail.connect.return_value = False
    with pytest.raises(OSError, match="did not return True"), ubus_connection(mock_fail):
        pass

    mock_ok: Any = MagicMock()
    mock_ok.connect.return_value = True
    with ubus_connection(mock_ok) as conn:
        assert conn is mock_ok

    assert unwrap_ubus_response([{"status": "ok"}]) == {"status": "ok"}
    assert unwrap_ubus_response([]) == []
    assert unwrap_ubus_response({"status": "ok"}) == {"status": "ok"}
    assert unwrap_ubus_response(None) is None


@given(
    path=st.from_regex(r"[a-z0-9_]{1,12}\.txt", fullmatch=True),
    data=st.binary(min_size=1, max_size=64),
)
def test_push_file_ubus_success(path: str, data: bytes) -> None:
    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "accepted", "path": path, "bytes_requested": len(data)}]

    res = push_file_ubus(path, data, ubus_module=mock_ubus)
    assert res is True
    assert mock_ubus.call.called
    call_args = mock_ubus.call.call_args[0]
    assert call_args[0] == "mcubridge"
    assert call_args[1] == "file_write"
    try:
        expected_data = data.decode("utf-8")
        expected_encoding = "utf-8"
    except UnicodeDecodeError:
        expected_data = data.hex()
        expected_encoding = "hex"
    assert call_args[2] == {"path": path, "data": expected_data, "encoding": expected_encoding}


def test_push_file_ubus_binary_hex_fallback() -> None:
    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "accepted", "path": "bin.dat", "bytes_requested": 3}]

    res = push_file_ubus("bin.dat", b"\xff\xfe\x00", ubus_module=mock_ubus)
    assert res is True
    call_args = mock_ubus.call.call_args[0]
    assert call_args[2]["data"] == "fffe00"
    assert call_args[2]["encoding"] == "hex"


def test_push_file_ubus_failure_returns_false() -> None:
    mock_ubus: Any = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "error"}]

    assert push_file_ubus("test.txt", b"data", ubus_module=mock_ubus) is False

    # Connection failure
    mock_ubus.connect.return_value = False
    assert push_file_ubus("test.txt", b"data", ubus_module=mock_ubus) is False

    # Exception
    mock_ubus.connect.side_effect = OSError("Connection refused")
    assert push_file_ubus("test.txt", b"data", ubus_module=mock_ubus) is False


def test_push_file_direct_ubus() -> None:
    # 1. When UBUS succeeds
    mock_ubus_ok = MagicMock()
    mock_ubus_ok.connect.return_value = True
    mock_ubus_ok.call.return_value = [{"status": "accepted"}]
    push_file("test.txt", b"data", ubus_module=mock_ubus_ok)
    mock_ubus_ok.call.assert_called_once_with(
        "mcubridge", "file_write", {"path": "test.txt", "data": "data", "encoding": "utf-8"}
    )

    # 2. When UBUS fails, exit(1) is called
    mock_ubus_err = MagicMock()
    mock_ubus_err.connect.return_value = False
    with pytest.raises(SystemExit) as exc_info:
        push_file("test.txt", b"data", ubus_module=mock_ubus_err)
    assert exc_info.value.code == 1


def test_main_cli_validation(tmp_path: Path) -> None:
    test_file = tmp_path / "sample.txt"
    test_file.write_bytes(b"content to push")

    pushed_args: list[tuple[str, bytes]] = []

    def mock_push(target: str, data: bytes) -> None:
        pushed_args.append((target, data))

    orig_handler = _file_push.push_file_handler
    _file_push.push_file_handler = mock_push
    try:
        # Push to Linux path
        cli_main(test_file, "/tmp/sample.txt", mcu=False)
        assert len(pushed_args) == 1
        assert pushed_args[0][0] == "tmp/sample.txt"
        assert pushed_args[0][1] == b"content to push"

        # Push to MCU path
        cli_main(test_file, "/sketch.bin", mcu=True)
        assert len(pushed_args) == 2
        assert pushed_args[1][0] == "mcu/sketch.bin"
    finally:
        _file_push.push_file_handler = orig_handler


def test_file_push_cli_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_file = tmp_path / "local.txt"
    local_file.write_bytes(b"data")
    mock_push = MagicMock()
    orig = _file_push.push_file_handler
    _file_push.push_file_handler = mock_push
    try:
        monkeypatch.setattr("sys.argv", ["mcubridge-file-push", str(local_file), "mcu/remote.txt"])
        _file_push.app(standalone_mode=False)
        mock_push.assert_called_once_with("mcu/remote.txt", b"data")
    finally:
        _file_push.push_file_handler = orig


def test_file_push_cli_error_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nonexistent = tmp_path / "nonexistent.txt"
    monkeypatch.setattr("sys.argv", ["mcubridge-file-push", str(nonexistent), "mcu/remote.txt"])
    with pytest.raises(SystemExit):
        _file_push.app(standalone_mode=False)
