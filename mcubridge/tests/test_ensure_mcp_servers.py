"""Unit tests for ensure_mcp_servers tool (SIL-2 / Rule 11 / Rule 18)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

from hypothesis import given, settings, strategies as st
import pytest

from tools import ensure_mcp_servers


def test_is_port_listening_closed() -> None:
    # Port 1 is rarely if ever open locally
    assert not ensure_mcp_servers.is_port_listening("127.0.0.1", 1, timeout_sec=0.1)


def test_stop_gateway_no_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_pid = tmp_path / "gateway.pid"
    monkeypatch.setattr(ensure_mcp_servers, "GATEWAY_PID_FILE", fake_pid)
    # Should not raise
    ensure_mcp_servers.terminate_gateway()
    assert not fake_pid.exists()


@settings(max_examples=20)
@given(pid=st.integers(min_value=10000, max_value=999999))
def test_stop_gateway_with_pid(pid: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fake_pid = Path(tmp) / "gateway.pid"
        fake_pid.write_text(str(pid), encoding="utf-8")
        mock_kill = MagicMock(side_effect=ProcessLookupError)
        with (
            patch.object(ensure_mcp_servers, "GATEWAY_PID_FILE", fake_pid),
            patch.object(ensure_mcp_servers.os, "kill", mock_kill),
        ):
            ensure_mcp_servers.terminate_gateway()
        assert not fake_pid.exists()
        mock_kill.assert_called_once_with(pid, 15)


def test_sync_mcp_configs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    home_dir = tmp_path / "home"
    cfg_workspace = repo_root / ".agent" / "mcp_config.json"
    cfg_user = home_dir / ".gemini" / "config" / "mcp_config.json"

    cfg_workspace.parent.mkdir(parents=True, exist_ok=True)
    cfg_workspace.write_text(
        json.dumps({"mcpServers": {"grpcurl-mcp": {"command": "old"}, "custom": {"command": "keep"}}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(ensure_mcp_servers, "REPO_ROOT", repo_root)
    monkeypatch.setattr(ensure_mcp_servers, "HOME", home_dir)

    ensure_mcp_servers.sync_mcp_configs(Path("/bin/semgrep"), Path("/bin/serial-mcp-server"))

    ws_data = json.loads(cfg_workspace.read_text(encoding="utf-8"))
    assert ws_data["mcpServers"]["custom"] == {"command": "keep"}
    assert ws_data["mcpServers"]["semgrep"]["command"] == "semgrep"
    assert ws_data["mcpServers"]["serial-mcp-server"]["command"] == "serial-mcp-server"
    assert ws_data["mcpServers"]["grpcurl-mcp"]["command"] == "grpcurl-mcp"

    user_data = json.loads(cfg_user.read_text(encoding="utf-8"))
    assert user_data["mcpServers"]["semgrep"]["command"] == "/bin/semgrep"
    assert user_data["mcpServers"]["serial-mcp-server"]["command"] == "/bin/serial-mcp-server"
    assert user_data["mcpServers"]["grpcurl-mcp"]["command"] == str(home_dir / ".local" / "bin" / "grpcurl-mcp")


def test_main_stop_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_stop = MagicMock()
    monkeypatch.setattr(ensure_mcp_servers, "terminate_gateway", mock_stop)

    ensure_mcp_servers.main(stop_gateway=True)
    mock_stop.assert_called_once()
