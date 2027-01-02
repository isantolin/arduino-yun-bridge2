"""Unit tests for asyncssh and openwrt-luci-rpc integrations."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from unittest.mock import patch
from hypothesis import given, settings, strategies as st
import pytest
from pytest_mock import MockerFixture
from tools.audit import validate_luci
from tools.emulation import hardware_harness, sync_to_vm


@settings(max_examples=15)
@given(
    host=st.from_regex(r"192\.168\.[0-9]{1,3}\.[0-9]{1,3}", fullmatch=True),
    user=st.from_regex(r"[a-z]{3,8}", fullmatch=True),
)
def test_validate_luci_rpc_endpoint_success(host: str, user: str) -> None:
    mock_rpc = MagicMock()
    mock_rpc.is_logged_in.return_value = True
    with patch("openwrt_luci_rpc.OpenWrtRpc", return_value=mock_rpc):
        code = validate_luci.validate_luci_rpc_endpoint(host, user, "secret")
    assert code == 0
    mock_rpc.is_logged_in.assert_called_once()


def test_validate_luci_rpc_endpoint_login_failure(mocker: MockerFixture) -> None:
    mock_rpc = MagicMock()
    mock_rpc.is_logged_in.return_value = False

    mocker.patch("openwrt_luci_rpc.OpenWrtRpc", return_value=mock_rpc)
    code = validate_luci.validate_luci_rpc_endpoint("192.168.1.1", "root", "wrong")
    assert code == 1
    mock_rpc.is_logged_in.assert_called_once()


def test_validate_luci_rpc_endpoint_exception_handling(mocker: MockerFixture) -> None:
    from openwrt_luci_rpc.exceptions import InvalidLuciLoginError

    mocker.patch("openwrt_luci_rpc.OpenWrtRpc", side_effect=InvalidLuciLoginError("Bad auth"))
    code = validate_luci.validate_luci_rpc_endpoint("192.168.1.1", "root", "bad")
    assert code == 1


def test_validate_luci_app_success() -> None:
    assert validate_luci.validate_luci_app() == 0


def test_validate_luci_app_syntax_error(tmp_path: Path) -> None:
    fake_luci = tmp_path / "luci-app-mcubridge"
    fake_js_dir = fake_luci / "htdocs" / "luci-static" / "resources" / "view" / "mcubridge"
    fake_js_dir.mkdir(parents=True)
    fake_menu_dir = fake_luci / "root" / "usr" / "share" / "luci" / "menu.d"
    fake_menu_dir.mkdir(parents=True)

    # Valid JSON
    (fake_luci / "test.json").write_text("{}", encoding="utf-8")
    # Invalid JS syntax
    (fake_js_dir / "bad.js").write_text("return { invalid syntax !!!", encoding="utf-8")

    assert validate_luci.validate_luci_app(root_dir=tmp_path) == 1


def test_validate_luci_app_rejects_file_exec_and_acl_drift(tmp_path: Path) -> None:
    fake_luci = tmp_path / "luci-app-mcubridge"
    fake_js_dir = fake_luci / "htdocs" / "luci-static" / "resources" / "view" / "mcubridge"
    fake_js_dir.mkdir(parents=True)
    fake_acl_dir = fake_luci / "root" / "usr" / "share" / "rpcd" / "acl.d"
    fake_acl_dir.mkdir(parents=True)
    proto_dir = tmp_path / "tools" / "protocol"
    proto_dir.mkdir(parents=True)

    (fake_acl_dir / "luci-app-mcubridge.json").write_text(
        '{"luci-app-mcubridge": {"write": {"file-exec": {"/usr/bin/foo": ["exec"]}}}}\n',
        encoding="utf-8",
    )
    (proto_dir / "config_schema.proto").write_text(
        "message TopicAuthorization {\n  bool file_read = 1;\n  bool spi_begin = 2;\n}\n",
        encoding="utf-8",
    )
    (fake_js_dir / "config_schema.json").write_text(
        '{"properties": {"debug": {"type": "boolean", "default": false}}}\n',
        encoding="utf-8",
    )
    (fake_js_dir / "config.js").write_text(
        "applySchemaDefault(o, 'debug', true);\n"
        "var opts = [['cloud_allow_file_read'], ['cloud_allow_shell_run']];\n",
        encoding="utf-8",
    )

    assert validate_luci.validate_luci_app(root_dir=tmp_path) == 1


def test_run_remote_ssh_success(mocker: MockerFixture) -> None:
    mock_conn = AsyncMock()
    mock_res = MagicMock()
    mock_res.exit_status = 0
    mock_res.stdout = "output-ok"
    mock_res.stderr = ""
    mock_conn.run.return_value = mock_res

    mock_connect = AsyncMock()
    mock_connect.__aenter__.return_value = mock_conn

    mocker.patch("asyncssh.connect", return_value=mock_connect)
    exit_code, stdout, stderr = sync_to_vm.run_remote_ssh("echo test", "192.168.122.200", user="root")
    assert exit_code == 0
    assert stdout == "output-ok"
    assert stderr == ""
    mock_conn.run.assert_awaited_once_with("echo test")


def test_run_remote_ssh_error_with_check(mocker: MockerFixture) -> None:
    mock_conn = AsyncMock()
    mock_res = MagicMock()
    mock_res.exit_status = 127
    mock_res.stdout = ""
    mock_res.stderr = "command not found"
    mock_conn.run.return_value = mock_res

    mock_connect = AsyncMock()
    mock_connect.__aenter__.return_value = mock_conn

    mocker.patch("asyncssh.connect", return_value=mock_connect)
    with pytest.raises(RuntimeError, match="Remote command failed on 192.168.122.200"):
        sync_to_vm.run_remote_ssh("bad_cmd", "192.168.122.200", user="root", check=True)


def test_sync_push_file_sftp(tmp_path: Path, mocker: MockerFixture) -> None:
    test_file = tmp_path / "hello.txt"
    test_file.write_text("content", encoding="utf-8")

    mock_sftp = AsyncMock()
    mock_conn = AsyncMock()
    mock_sftp_ctx = MagicMock()
    mock_sftp_ctx.__aenter__ = AsyncMock(return_value=mock_sftp)
    mock_sftp_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_conn.start_sftp_client = MagicMock(return_value=mock_sftp_ctx)

    mock_connect = AsyncMock()
    mock_connect.__aenter__.return_value = mock_conn

    mocker.patch("asyncssh.connect", return_value=mock_connect)
    sync_to_vm.push_file(test_file, "/tmp/hello.txt", "192.168.122.200", "root", mode="0755")
    mock_sftp.makedirs.assert_awaited_once_with("/tmp", exist_ok=True)
    mock_sftp.put.assert_awaited_once_with(str(test_file), "/tmp/hello.txt")
    mock_sftp.chmod.assert_awaited_once_with("/tmp/hello.txt", 0o755)


def test_tar_push_asyncssh(tmp_path: Path, mocker: MockerFixture) -> None:
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "sample.py").write_text("print('sample')\n", encoding="utf-8")

    mock_proc = AsyncMock()
    mock_proc.stdin = MagicMock()
    mock_proc.stdin.write = MagicMock()
    mock_proc.stdin.drain = AsyncMock()
    mock_proc.stdin.write_eof = MagicMock()
    mock_proc.wait = AsyncMock()
    mock_proc.exit_status = 0

    mock_conn = AsyncMock()
    mock_conn.run = AsyncMock()
    mock_conn.create_process.return_value = mock_proc

    mock_connect = AsyncMock()
    mock_connect.__aenter__.return_value = mock_conn

    mocker.patch("asyncssh.connect", return_value=mock_connect)
    sync_to_vm.tar_push(source_dir, "/tmp/target", "192.168.122.200", "root")
    mock_conn.run.assert_awaited_once_with("mkdir -p '/tmp/target'", check=True)
    mock_conn.create_process.assert_awaited_once_with("tar -xzf - -C '/tmp/target'", encoding=None)
    assert mock_proc.stdin.write.called
    mock_proc.stdin.drain.assert_awaited_once()
    mock_proc.stdin.write_eof.assert_called_once()
    mock_proc.wait.assert_awaited_once()


def test_hardware_harness_run_ssh_command(mocker: MockerFixture) -> None:
    mock_conn = AsyncMock()
    mock_res = MagicMock()
    mock_res.exit_status = 0
    mock_res.stdout = "harness-output"
    mock_res.stderr = ""
    mock_conn.run.return_value = mock_res

    mock_connect = AsyncMock()
    mock_connect.__aenter__.return_value = mock_conn

    mocker.patch("asyncssh.connect", return_value=mock_connect)
    code, out, err = asyncio.run(hardware_harness.run_ssh_command("192.168.122.200", "root", "uptime", timeout=5.0))
    assert code == 0
    assert out == "harness-output"
    assert err == ""
    mock_conn.run.assert_awaited_once_with("uptime")


def test_hardware_harness_rotate_local(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake_uci_dir = tmp_path / "etc" / "config"
    fake_uci_dir.mkdir(parents=True)
    snippet_path = tmp_path / "secret.h"
    mock_mod = MagicMock()
    mock_mod.generate_and_apply_credentials.return_value = "aabbccddeeff11223344556677889900"
    hardware_harness.rotate(
        local=fake_uci_dir,
        emit_sketch_snippet=snippet_path,
        length=32,
        force=True,
        no_restart=True,
        rotate_loader=lambda: mock_mod,
    )
    captured = capsys.readouterr()
    assert "BRIDGE_SERIAL_SHARED_SECRET" in captured.out
    assert "redacted from stdout" in captured.out
    assert "aabbccddeeff11223344556677889900" not in captured.out
    assert "aabbccddeeff11223344556677889900" not in captured.err
    assert snippet_path.is_file()
    assert (snippet_path.stat().st_mode & 0o777) == 0o600
    snippet_text = snippet_path.read_text(encoding="utf-8")
    assert '#define BRIDGE_SERIAL_SHARED_SECRET "aabbccddeeff11223344556677889900"' in snippet_text


def test_hardware_harness_rotate_missing_secret_redacts_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_uci_dir = tmp_path / "etc" / "config"
    fake_uci_dir.mkdir(parents=True)
    mock_mod = MagicMock()
    mock_mod.generate_and_apply_credentials.return_value = "ZZZ_NOT_HEX_SENSITIVE_TOKEN"
    hardware_harness.rotate(
        local=fake_uci_dir,
        length=32,
        force=True,
        no_restart=True,
        rotate_loader=lambda: mock_mod,
    )
    captured = capsys.readouterr()
    assert "Warning: Could not extract SERIAL_SECRET from rotation output." in captured.err
    assert "ZZZ_NOT_HEX_SENSITIVE_TOKEN" not in captured.out
    assert "ZZZ_NOT_HEX_SENSITIVE_TOKEN" not in captured.err
