"""Exhaustive tests for pin_rest_cgi, mcubridge_led_control, and mcubridge_hw_smoke scripts. [SIL-2]"""

from __future__ import annotations

from collections.abc import Callable
import importlib.util
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from dirty_equals import Contains, IsPartialDict
from hypothesis import given, strategies as st
import pytest
from pytest_mock import MockerFixture

# Dynamically import pin_rest_cgi
script_path = Path(__file__).parent.parent / "scripts" / "pin_rest_cgi.py"
spec = importlib.util.spec_from_file_location("pin_rest_cgi", str(script_path))
if spec is None or spec.loader is None:
    raise ImportError("Could not load pin_rest_cgi.py")
pin_rest_cgi: Any = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pin_rest_cgi)
application = pin_rest_cgi.application
extract_pin_from_path = pin_rest_cgi.extract_pin_from_path

# Dynamically import mcubridge_led_control and mcubridge_hw_smoke
_led_path = Path(__file__).parent.parent / "scripts" / "mcubridge_led_control.py"
_led_spec = importlib.util.spec_from_file_location("mcubridge_led_control", str(_led_path))
if _led_spec is None or _led_spec.loader is None:
    raise ImportError("Could not load mcubridge_led_control.py")
led_control: Any = importlib.util.module_from_spec(_led_spec)
_led_spec.loader.exec_module(led_control)

_smoke_path = Path(__file__).parent.parent / "scripts" / "mcubridge_hw_smoke.py"
_smoke_spec = importlib.util.spec_from_file_location("mcubridge_hw_smoke", str(_smoke_path))
if _smoke_spec is None or _smoke_spec.loader is None:
    raise ImportError("Could not load mcubridge_hw_smoke.py")
hw_smoke: Any = importlib.util.module_from_spec(_smoke_spec)
_smoke_spec.loader.exec_module(hw_smoke)


@pytest.fixture
def cgi_env() -> Callable[..., dict[str, Any]]:
    def _make_env(path: str = "/pin/13", method: str = "POST", body: bytes | None = None) -> dict[str, Any]:
        env: dict[str, Any] = {
            "PATH_INFO": path,
            "REQUEST_METHOD": method,
            "CONTENT_LENGTH": str(len(body)) if body else "0",
            "wsgi.input": io.BytesIO(body or b""),
        }
        return env

    return _make_env


@given(
    prefix=st.sampled_from(["", "/", "/arduino", "arduino"]),
    kind=st.sampled_from(["pin", "digital"]),
    pin=st.integers(min_value=0, max_value=255),
    query=st.sampled_from(["", "?foo=bar", "?v=1"]),
    bad=st.sampled_from(["", "/invalid/path", "/pin/notanumber", "/analog/3"]),
)
def test_extract_pin_from_path(prefix: str, kind: str, pin: int, query: str, bad: str) -> None:
    """Validate declarative URI pin parser across supported route patterns."""
    path = f"{prefix}/{kind}/{pin}{query}" if prefix else f"/{kind}/{pin}{query}"
    assert extract_pin_from_path(path) == pin
    assert extract_pin_from_path(bad) is None


def test_cgi_success(cgi_env: Any, mocker: MockerFixture) -> None:
    env = cgi_env(body=json.dumps({"state": "ON"}).encode("utf-8"))
    start_response = mocker.MagicMock()
    mock_ubus = mocker.MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "accepted"}]
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus)

    res = application(env, start_response)
    assert start_response.called
    assert start_response.call_args[0][0] == Contains("200 OK")
    mock_ubus.call.assert_called_once_with("mcubridge", "digital_write", {"pin": 13, "value": 1})

    data = json.loads(res[0])
    assert data == IsPartialDict({"status": "accepted"})


def test_cgi_invalid_path(cgi_env: Any, mocker: MockerFixture) -> None:
    env = cgi_env(path="/invalid")
    start_response = mocker.MagicMock()
    application(env, start_response)
    assert start_response.call_args[0][0] == Contains("400 Bad Request")


def test_cgi_invalid_method(cgi_env: Any, mocker: MockerFixture) -> None:
    env = cgi_env(method="GET")
    start_response = mocker.MagicMock()
    application(env, start_response)
    assert start_response.call_args[0][0] == Contains("405 Method Not Allowed")


def test_cgi_invalid_state(cgi_env: Any, mocker: MockerFixture) -> None:
    env = cgi_env(body=json.dumps({"state": "INVALID"}).encode("utf-8"))
    start_response = mocker.MagicMock()
    application(env, start_response)
    assert start_response.call_args[0][0] == Contains("400 Bad Request")


def test_cgi_internal_error(cgi_env: Any, mocker: MockerFixture) -> None:
    env = cgi_env(body=json.dumps({"state": "ON"}).encode("utf-8"))
    start_response = mocker.MagicMock()
    mock_ubus = mocker.MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.side_effect = OSError("fail")
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus)

    res = application(env, start_response)
    assert start_response.call_args[0][0] == Contains("500 Internal Server Error")
    data = json.loads(res[0])
    assert data["message"] == "Internal server error"
    assert "fail" not in data["message"]


def test_cgi_hardening_validation_and_no_cors_wildcard(cgi_env: Any, mocker: MockerFixture) -> None:
    # Missing/empty state must be rejected with 400
    start_response = mocker.MagicMock()
    application(cgi_env(body=b"{}"), start_response)
    assert start_response.call_args[0][0] == Contains("400 Bad Request")
    headers = dict(start_response.call_args[0][1])
    assert "Access-Control-Allow-Origin" not in headers

    # OPTIONS must not return wildcard CORS 204
    start_response_opt = mocker.MagicMock()
    application(cgi_env(method="OPTIONS"), start_response_opt)
    assert start_response_opt.call_args[0][0] == Contains("405 Method Not Allowed")

    # Oversized payload rejected with 413
    start_response_big = mocker.MagicMock()
    env_big = cgi_env(body=b"")
    env_big["CONTENT_LENGTH"] = "5000"
    application(env_big, start_response_big)
    assert start_response_big.call_args[0][0] == Contains("413 Payload Too Large")

    # Invalid / negative Content-Length rejected with 400
    for bad_len in ("-1", "abc"):
        sr = mocker.MagicMock()
        env_bad = cgi_env(body=b"")
        env_bad["CONTENT_LENGTH"] = bad_len
        application(env_bad, sr)
        assert sr.call_args[0][0] == Contains("400 Bad Request")

    # Malformed JSON rejected with 400
    sr_json = mocker.MagicMock()
    application(cgi_env(body=b"{bad json"), sr_json)
    assert sr_json.call_args[0][0] == Contains("400 Bad Request")

    # Out-of-range pin rejected with 400
    sr_pin = mocker.MagicMock()
    application(cgi_env(path="/pin/101", body=b'{"state": "ON"}'), sr_pin)
    assert sr_pin.call_args[0][0] == Contains("400 Bad Request")

    # RuntimeError from UBUS returns sanitized 500
    sr_rt = mocker.MagicMock()
    mocker.patch.object(pin_rest_cgi, "ubus", None)
    res_rt = application(cgi_env(body=b'{"state": "ON"}'), sr_rt)
    assert sr_rt.call_args[0][0] == Contains("500 Internal Server Error")
    assert json.loads(res_rt[0])["message"] == "Internal server error"

    # CLI rejects out-of-range pins
    with pytest.raises(ValueError, match="Invalid pin"):
        pin_rest_cgi.control(pin=101, state="ON")


def test_pin_rest_cgi_set_pin_digital_sync_error(mocker: MockerFixture) -> None:
    mocker.patch.object(pin_rest_cgi, "ubus", None)
    with pytest.raises(RuntimeError, match="Native OpenWrt UBUS module unavailable"):
        pin_rest_cgi.set_pin_digital_sync(13, 1)

    mock_ubus = mocker.MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.side_effect = OSError("UBUS failure")
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus)
    with pytest.raises(OSError, match="UBUS failure"):
        pin_rest_cgi.set_pin_digital_sync(13, 1)
    assert mock_ubus.connect.called
    mock_ubus.call.assert_called_once_with("mcubridge", "digital_write", {"pin": 13, "value": 1})

    mock_ubus_ok = mocker.MagicMock()
    mock_ubus_ok.connect.return_value = True
    mock_ubus_ok.call.return_value = [{"status": "accepted"}]
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus_ok)
    pin_rest_cgi.set_pin_digital_sync(13, 1)
    assert mock_ubus_ok.connect.called
    mock_ubus_ok.call.assert_called_once_with("mcubridge", "digital_write", {"pin": 13, "value": 1})

    mock_ubus_rejected = mocker.MagicMock()
    mock_ubus_rejected.connect.return_value = True
    mock_ubus_rejected.call.return_value = [{"status": "error", "message": "Serial service unavailable"}]
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus_rejected)
    with pytest.raises(RuntimeError, match="was not accepted"):
        pin_rest_cgi.set_pin_digital_sync(13, 1)


def test_pin_rest_cgi_application_branches(mocker: MockerFixture) -> None:
    start_response = mocker.MagicMock()
    body = b'{"state": "ON"}'
    env = {
        "PATH_INFO": "/pin/13",
        "REQUEST_METHOD": "POST",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }

    mock_ubus = mocker.MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "accepted"}]
    mocker.patch.object(pin_rest_cgi, "ubus", mock_ubus)
    res = pin_rest_cgi.application(env, start_response)
    assert res
    start_response.assert_called_once()
    mock_ubus.call.assert_called_once_with("mcubridge", "digital_write", {"pin": 13, "value": 1})

    start_response_err = mocker.MagicMock()
    env_invalid = {"PATH_INFO": "/invalid", "REQUEST_METHOD": "GET"}
    res_err = pin_rest_cgi.application(env_invalid, start_response_err)
    assert res_err
    assert start_response_err.call_args[0][0] == "400 Bad Request"
    assert start_response_err.call_args[0][1] == Contains(("Content-Type", "application/json"))


def test_mcubridge_led_control_ubus_contract() -> None:
    """Verify mcubridge_led_control uses direct python-ubus API and accepts 'accepted' status."""
    mock_ubus = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "accepted", "pin": 13, "value": 1}]

    assert led_control.set_digital_pin(13, 1, ubus_module=mock_ubus)
    mock_ubus.connect.assert_called_once_with()
    mock_ubus.call.assert_called_once_with("mcubridge", "digital_write", {"pin": 13, "value": 1})

    mock_ubus.call.return_value = [{"status": "error"}]
    assert not led_control.set_digital_pin(13, 0, ubus_module=mock_ubus)


def test_mcubridge_hw_smoke_ubus_contract(mocker: MockerFixture) -> None:
    """Verify mcubridge_hw_smoke unwraps list[dict] and validates actual status/clock payloads."""
    mock_ubus = MagicMock()
    mock_ubus.connect.return_value = True
    mock_ubus.call.return_value = [{"status": "ok", "connected": True, "synchronized": True}]

    res = hw_smoke.ubus_call("mcubridge", "ping", ubus_module=mock_ubus)
    assert res == {"status": "ok", "connected": True, "synchronized": True}
    mock_ubus.connect.assert_called_once_with()
    mock_ubus.call.assert_called_once_with("mcubridge", "ping", {})

    # Verify smoke_test parses actual UbusService status & clock_status schema
    responses = [
        {"status": "ok", "connected": True, "synchronized": True},
        {
            "synchronized": True,
            "version": "2.0.0",
            "metrics": {"link_state": "synchronized"},
            "bridge": {"is_synchronized": True},
        },
        {"status": "ok", "is_synchronized": True, "offset_us": 1250},
    ]
    mocker.patch.object(hw_smoke, "ubus_call", side_effect=responses)
    hw_smoke.smoke_test(json_output=True)

    # Verify smoke_test fails when status reports synchronized=False
    unsynced_responses = [
        {"status": "ok"},
        {"synchronized": False, "metrics": {"link_state": "unsynchronized"}, "bridge": {"is_synchronized": False}},
        {"status": "ok", "is_synchronized": False},
    ]
    mocker.patch.object(hw_smoke, "ubus_call", side_effect=unsynced_responses)
    with pytest.raises(hw_smoke.typer.Exit) as exc_info:
        hw_smoke.smoke_test(json_output=True)
    assert exc_info.value.exit_code == 1
