"""Unit tests for Pigweed MetricService gateway auditing in tools.emulation.pw_emu_runner."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from hypothesis import given, strategies as st
import pytest

from tools.emulation import pw_emu_runner


@given(
    dev_sessions=st.integers(min_value=0, max_value=10),
    cli_sessions=st.integers(min_value=0, max_value=10),
    dispatches=st.integers(min_value=0, max_value=10),
    acl_denials=st.integers(min_value=0, max_value=5),
    min_dev=st.integers(min_value=1, max_value=5),
    min_disp=st.integers(min_value=0, max_value=5),
)
def test_audit_gateway_pw_metrics_threshold_property(
    dev_sessions: int,
    cli_sessions: int,
    dispatches: int,
    acl_denials: int,
    min_dev: int,
    min_disp: int,
) -> None:
    """Gateway metrics audit passes iff sessions, dispatches, and zero ACL denials hold."""
    snapshot: dict[str, Any] = {
        "gateway": {
            "device_sessions_opened": dev_sessions,
            "client_sessions_opened": cli_sessions,
            "dispatches_total": dispatches,
            "client_rejections_total": 0,
            "acl_denials_total": acl_denials,
        }
    }
    expected = dev_sessions >= min_dev and cli_sessions >= 1 and dispatches >= min_disp and acl_denials == 0
    with patch.object(pw_emu_runner, "fetch_gateway_pw_metrics", return_value=snapshot):
        assert (
            pw_emu_runner.audit_gateway_pw_metrics(min_device_sessions=min_dev, min_dispatches=min_disp) is expected
        )


@given(snapshot=st.sampled_from([{}, {"gateway": "not-a-dict"}]))
def test_audit_gateway_pw_metrics_rejects_malformed_snapshots(snapshot: dict[str, Any]) -> None:
    """Missing or non-dict gateway group fails the audit cleanly."""
    with patch.object(pw_emu_runner, "fetch_gateway_pw_metrics", return_value=snapshot):
        assert pw_emu_runner.audit_gateway_pw_metrics(min_device_sessions=1, min_dispatches=0) is False


def test_audit_gateway_pw_metrics_handles_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Transport or RPC exceptions return False cleanly without crashing teardown."""

    def _boom(**_kwargs: Any) -> dict[str, Any]:
        raise OSError("connection refused")

    monkeypatch.setattr(pw_emu_runner, "fetch_gateway_pw_metrics", _boom)

    assert pw_emu_runner.audit_gateway_pw_metrics() is False


def test_fetch_gateway_pw_metrics_uses_detokenizer_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """fetch_gateway_pw_metrics parses the MetricService tree and always closes its TLS session."""
    closed: list[bool] = []
    db_args: list[Path | None] = []

    class _FakeChannel:
        rpcs: object = object()

    class _FakeRpcClient:
        def channel(self, _cid: int) -> _FakeChannel:
            return _FakeChannel()

    class _FakeSession:
        def __init__(self, _sock: Any) -> None:
            self.errors: list[OSError] = []
            self.rpc_client = _FakeRpcClient()

        def close(self) -> None:
            closed.append(True)

    def _fake_build_detokenizer(*, token_database: Path | None = None) -> tuple[object, Path | None]:
        db_args.append(token_database)
        return object(), token_database

    def _fake_open_socket(_host: str, _port: int, _timeout_s: float) -> Any:
        return object()

    def _fake_collect_metrics(_rpcs: Any, _detok: Any, *, timeout_s: float = 5.0) -> dict[str, Any]:
        assert timeout_s > 0
        return {"gateway": {"dispatches_total": 4}}

    monkeypatch.setattr(pw_emu_runner, "open_tls_client_socket", _fake_open_socket)
    monkeypatch.setattr(pw_emu_runner, "TlsMetricSession", _FakeSession)
    monkeypatch.setattr(pw_emu_runner, "build_detokenizer", _fake_build_detokenizer)
    monkeypatch.setattr(pw_emu_runner, "collect_metrics_tree", _fake_collect_metrics)

    missing_bin = tmp_path / "missing-gateway"
    res = pw_emu_runner.fetch_gateway_pw_metrics(gateway_binary=missing_bin)
    assert res == {"gateway": {"dispatches_total": 4}}
    assert closed == [True]
    assert db_args == [None]

    fake_bin = tmp_path / "mcubridge-gateway-cpp"
    fake_bin.write_bytes(b"ELF")
    res2 = pw_emu_runner.fetch_gateway_pw_metrics(gateway_binary=fake_bin)
    assert res2 == {"gateway": {"dispatches_total": 4}}
    assert db_args == [None, fake_bin]
