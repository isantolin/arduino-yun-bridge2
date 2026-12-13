"""Test suite for Protobuf SSOT integrity, dead definition audits, and strong typing. [SIL-2]"""

from collections.abc import Sequence
import json
import re
from pathlib import Path
import subprocess
from typing import Any, cast

from google.protobuf.descriptor import FieldDescriptor
from hypothesis import given, strategies as st
import pytest
from pytest_mock import MockerFixture
from typer.testing import CliRunner

from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
from mcubridge.protocol import protocol
from tools.audit import codebase_auditor
from tools.audit.codebase_auditor import app, audit_ast_integrity, audit_proto_integrity, audit_proto_usage

runner = CliRunner()


def test_audit_proto_integrity_clean(mocker: MockerFixture) -> None:
    """SIL-2: Verify canonical mcubridge.proto contains zero dead or abandoned definitions."""
    if not codebase_auditor.shutil.which("buf"):
        mocker.patch.object(codebase_auditor.shutil, "which", return_value="buf")
        mocker.patch.object(
            codebase_auditor,
            "run_command",
            return_value=subprocess.CompletedProcess(["buf"], 0, stdout="", stderr=""),
        )
    findings = audit_proto_integrity()
    assert findings == []


def test_audit_proto_usage_clean() -> None:
    assert audit_proto_usage() == []


def test_audit_proto_integrity_catches_buf_violations(tmp_path: Path, mocker: MockerFixture) -> None:
    """SIL-2: Verify auditor deterministically catches Protobuf violations using Buf."""
    mock_proto = tmp_path / "invalid.proto"
    content = """syntax = "proto3";

package rpc.pb;

message InvalidCasing {
  string BadCamelCaseField = 1;
}
"""
    mock_proto.write_text(content, encoding="utf-8")

    if not codebase_auditor.shutil.which("buf"):
        mocker.patch.object(codebase_auditor.shutil, "which", return_value="buf")
        mocker.patch.object(
            codebase_auditor,
            "run_command",
            return_value=subprocess.CompletedProcess(
                ["buf"],
                1,
                stdout='invalid.proto:6:10:Field name "BadCamelCaseField" must be lower_snake_case.\n',
                stderr="",
            ),
        )

    findings = audit_proto_integrity(mock_proto)

    assert len(findings) >= 1
    assert "Buf Lint Violation" in findings[0]
    assert "lower_snake_case" in findings[0]


def test_audit_proto_integrity_missing_file(tmp_path: Path) -> None:
    """SIL-2: Verify auditor returns appropriate finding when proto file does not exist."""
    missing = tmp_path / "missing.proto"
    findings = audit_proto_integrity(missing)
    assert len(findings) == 1
    assert "Protobuf File Missing" in findings[0] or "Protobuf spec missing" in findings[0]
    assert str(missing) in findings[0]


def test_audit_semgrep_reports_missing_executable(tmp_path: Path, mocker: MockerFixture) -> None:
    (tmp_path / ".semgrep.yml").write_text("rules: []\n", encoding="utf-8")
    mocker.patch.object(codebase_auditor, "ROOT", tmp_path)
    mocker.patch.object(codebase_auditor.shutil, "which", return_value=None)
    mocker.patch.object(codebase_auditor.os, "access", return_value=False)

    assert codebase_auditor.audit_semgrep() == ["Semgrep Executable Missing: 'semgrep' binary not found in PATH"]


def test_audit_semgrep_reports_execution_failure(tmp_path: Path, mocker: MockerFixture) -> None:
    (tmp_path / ".semgrep.yml").write_text("rules: []\n", encoding="utf-8")
    mocker.patch.object(codebase_auditor, "ROOT", tmp_path)
    mocker.patch.object(codebase_auditor.shutil, "which", return_value="semgrep")

    def _mock_cmd_fail(
        cmd: Sequence[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        _ = env
        return subprocess.CompletedProcess(list(cmd), 2, stdout='{"results":[]}', stderr="invalid rules")

    mocker.patch.object(codebase_auditor, "run_command", _mock_cmd_fail)

    assert codebase_auditor.audit_semgrep() == ["Semgrep Execution Error: invalid rules"]


def _mock_semgrep_json(mocker: MockerFixture, tmp_path: Path, payload: dict[str, object]) -> None:
    (tmp_path / ".semgrep.yml").write_text("rules: []\n", encoding="utf-8")
    mocker.patch.object(codebase_auditor, "ROOT", tmp_path)
    mocker.patch.object(codebase_auditor.shutil, "which", return_value="semgrep")
    stdout = json.dumps(payload)

    def _mock_cmd(
        cmd: Sequence[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        _ = env
        return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")

    mocker.patch.object(codebase_auditor, "run_command", _mock_cmd)


def _partial_parse_error(start: int, end: int) -> dict[str, object]:
    return {
        "type": ["PartialParsing", []],
        "path": "src/Bridge.cpp",
        "spans": [{"start": {"line": start, "col": 1}, "end": {"line": end, "col": 1}}],
    }


def test_audit_semgrep_tolerates_short_partial_parsing(tmp_path: Path, mocker: MockerFixture) -> None:
    """A one-line PROGMEM declaration semgrep cannot parse is not a finding."""
    _mock_semgrep_json(mocker, tmp_path, {"results": [], "errors": [_partial_parse_error(10, 11)]})
    assert codebase_auditor.audit_semgrep() == []


def test_audit_semgrep_reports_large_unparsed_region(tmp_path: Path, mocker: MockerFixture) -> None:
    """SIL-2: a large region hidden from the rules must fail the audit."""
    _mock_semgrep_json(mocker, tmp_path, {"results": [], "errors": [_partial_parse_error(10, 40)]})
    assert codebase_auditor.audit_semgrep() == [
        "Semgrep Coverage Error [PartialParsing]: src/Bridge.cpp:10-40 - 31 lines unparsed (max 3)"
    ]


def test_audit_semgrep_reports_non_parsing_errors(tmp_path: Path, mocker: MockerFixture) -> None:
    """SIL-2: a timeout means the file was not analysed and must fail the audit."""
    error = {"type": "Timeout", "path": "src/hal/hal.cpp", "message": "Timeout when running rules\ndetails"}
    _mock_semgrep_json(mocker, tmp_path, {"results": [], "errors": [error]})
    assert codebase_auditor.audit_semgrep() == [
        "Semgrep Coverage Error [Timeout]: src/hal/hal.cpp - Timeout when running rules"
    ]


def test_audit_semgrep_reports_empty_output_as_execution_error(tmp_path: Path, mocker: MockerFixture) -> None:
    """SIL-2: Verify empty Semgrep stdout is never treated as a clean audit, even on exit code 0."""
    (tmp_path / ".semgrep.yml").write_text("rules: []\n", encoding="utf-8")
    mocker.patch.object(codebase_auditor, "ROOT", tmp_path)
    mocker.patch.object(codebase_auditor.shutil, "which", return_value="semgrep")

    def _mock_cmd_empty(
        cmd: Sequence[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        _ = env
        return subprocess.CompletedProcess(list(cmd), 0, stdout="   \n", stderr="")

    mocker.patch.object(codebase_auditor, "run_command", _mock_cmd_empty)

    assert codebase_auditor.audit_semgrep() == ["Semgrep Execution Error: Empty output received from Semgrep"]


def test_audit_config_suppressions_reports_matches_and_skips_ignored_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codebase_auditor, "ROOT", tmp_path)
    (tmp_path / "valid.yml").write_text("key: value\n", encoding="utf-8")
    (tmp_path / "suppressed.yml").write_text("ignore_errors: true\n", encoding="utf-8")
    ignored_dir = tmp_path / ".tox"
    ignored_dir.mkdir()
    (ignored_dir / "skip.yml").write_text("ignore_errors: true\n", encoding="utf-8")

    findings = codebase_auditor.audit_config_suppressions()

    assert len(findings) == 1
    assert "suppressed.yml" in findings[0]
    assert "skip.yml" not in findings[0]


def test_audit_ast_integrity_detects_violations_and_skips_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codebase_auditor, "ROOT", tmp_path)
    # Valid file
    (tmp_path / "valid.py").write_text("x = 1 + 2\n", encoding="utf-8")
    # Except with pass
    (tmp_path / "bad_except.py").write_text("try:\n    a = 1\nexcept Exception:\n    pass\n", encoding="utf-8")
    # Match case with pass
    (tmp_path / "bad_case.py").write_text("match 1:\n    case _:\n        pass\n", encoding="utf-8")
    # TYPE_CHECKING identifier
    (tmp_path / "bad_tc.py").write_text("from typing import TYPE_CHECKING\n", encoding="utf-8")
    # Syntax error file
    (tmp_path / "invalid_syntax.py").write_text("def broken(\n", encoding="utf-8")
    # Ignored directory
    ignored_dir = tmp_path / ".tox"
    ignored_dir.mkdir()
    (ignored_dir / "skip.py").write_text("try:\n    pass\nexcept Exception:\n    pass\n", encoding="utf-8")

    findings = audit_ast_integrity()

    assert any("bad_except.py" in f and "Catching exceptions with 'pass'" in f for f in findings)
    assert any("bad_case.py" in f and "Match case with 'pass'" in f for f in findings)
    assert any("bad_tc.py" in f and "TYPE_CHECKING dual-standard" in f for f in findings)
    assert any("invalid_syntax.py" in f and "AST Parse Error" in f for f in findings)
    assert not any("skip.py" in f for f in findings)
    assert not any("valid.py" in f for f in findings)


def test_protobuf_descriptor_purged_elements() -> None:
    """SIL-2: Verify compiled descriptor does not contain any abandoned messages or fields."""
    all_descriptors = (cloud_gateway_pb2.DESCRIPTOR, mcu_wire_pb2.DESCRIPTOR, config_schema_pb2.DESCRIPTOR)

    # 1. No retired messages or enums (DataFormats, StatusOptions, CapConfig, Status, FileWrite, etc.)
    for fd in all_descriptors:
        assert "DataFormats" not in fd.message_types_by_name
        assert "FileWrite" not in fd.message_types_by_name
        assert "HandshakeConfig" not in fd.message_types_by_name
        assert "UserProperty" not in fd.message_types_by_name
        assert "CloudSuffixes" not in fd.message_types_by_name
        assert "StatusOptions" not in fd.message_types_by_name
        assert "CapConfig" not in fd.message_types_by_name
        assert "Status" not in fd.enum_types_by_name
    assert "Write" not in mcu_wire_pb2.DESCRIPTOR.services_by_name["FileSystemService"].methods_by_name
    assert set(cloud_gateway_pb2.CloudQueuedPublish.DESCRIPTOR.fields_by_name) == {"topic_name", "payload"}
    assert set(config_schema_pb2.StatusReasons.DESCRIPTOR.fields_by_name) == {
        "sync_auth_mismatch",
        "sync_length_mismatch",
    }
    runtime_cfg_fields = set(config_schema_pb2.RuntimeConfig.DESCRIPTOR.fields_by_name)
    assert runtime_cfg_fields.isdisjoint(
        {"cloud_user", "cloud_pass", "cloud_http3_enabled", "cloud_http3_port", "cloud_http3_congestion_control"}
    )

    # 2. No data_formats file extension
    for fd in all_descriptors:
        assert "data_formats" not in fd.extensions_by_name

    # 3. No decorative handshake fields
    handshake_fields = config_schema_pb2.Handshake.DESCRIPTOR.fields_by_name
    assert "tag_algorithm" not in handshake_fields
    assert "tag_description" not in handshake_fields
    assert "hkdf_algorithm" not in handshake_fields
    assert "nonce_format_description" not in handshake_fields
    assert "aead_algorithm" not in handshake_fields
    assert "aead_description" not in handshake_fields

    # 4. Retired constants are absent from the canonical descriptor.
    constant_fields = config_schema_pb2.Constants.DESCRIPTOR.fields_by_name
    retired_constants = {
        "max_command_id",
        "invalid_id_sentinel",
        "rpc_null_terminator",
        "rpc_command_stride",
        "rpc_command_group_shift",
        "rpc_command_group_offset",
        "rpc_timer_overflow_threshold",
        "process_default_exit_code",
        "min_frame_size",
        "crc_initial",
        "crc_polynomial",
        "digital_low",
        "digital_high",
        "gpio_command_min",
        "gpio_command_max",
        "console_command_min",
        "console_command_max",
        "datastore_command_min",
        "datastore_command_max",
        "mailbox_command_min",
        "mailbox_command_max",
        "filesystem_command_min",
        "filesystem_command_max",
        "process_command_min",
        "process_command_max",
        "spi_command_min",
        "spi_command_max",
        "default_reconnect_delay",
        "clock_command_min",
        "clock_command_max",
        "cloud_expiry_pin",
        "cloud_expiry_datastore",
        "cloud_expiry_console",
        "bridge_snapshot_expiry_seconds",
        "max_filepath_length",
        "default_retry_limit",
        "max_pending_tx_frames",
        "uint8_mask",
    }
    assert retired_constants.isdisjoint(constant_fields)

    repo_root = Path(__file__).resolve().parent.parent.parent
    proto_files = sorted((repo_root / "tools" / "protocol").glob("*.proto"))
    assert proto_files
    allowed_reserved = {
        "reserved 93, 94;",
        'reserved "eeprom_transfer_resource_id", "eeprom_resource_max_bytes";',
        "reserved 26, 27;",
        'reserved "eeprom_read", "eeprom_write";',
    }
    for proto_path in proto_files:
        source = proto_path.read_text(encoding="utf-8")
        reserved_lines = [line.strip() for line in source.splitlines() if re.match(r"^\s*reserved\s+", line)]
        if proto_path.name == "config_schema.proto":
            assert set(reserved_lines) <= allowed_reserved, reserved_lines
        else:
            assert not reserved_lines, proto_path


def test_telemetry_routing_table_matches_schema_metadata() -> None:
    from mcubridge.protocol.gateway import gateway_control_pb2

    expected_map = {
        "Metrics": "daemon_metrics_blob",
        "SystemStatus": "system_status_blob",
        "BridgeSnapshot": "bridge_snapshot_blob",
        "HandshakeSnapshot": "handshake_snapshot_blob",
    }
    assert expected_map == protocol.TELEMETRY_TOPIC_FIELD_MAP
    assert protocol.TELEMETRY_DEFAULT_FIELD == "event_blob"
    assert "TelemetryReport" not in cloud_gateway_pb2.DESCRIPTOR.message_types_by_name

    fields_by_name = gateway_control_pb2.TelemetryReport.DESCRIPTOR.fields_by_name
    assert set(expected_map.values()) | {"event_topic", protocol.TELEMETRY_DEFAULT_FIELD} == set(fields_by_name)
    for topic_match, field_name in expected_map.items():
        options = fields_by_name[field_name].GetOptions()
        assert options.HasExtension(config_schema_pb2.telemetry_topic_match)
        assert options.Extensions[config_schema_pb2.telemetry_topic_match] == topic_match

    default_options = fields_by_name[protocol.TELEMETRY_DEFAULT_FIELD].GetOptions()
    assert default_options.HasExtension(config_schema_pb2.telemetry_topic_default)
    assert default_options.Extensions[config_schema_pb2.telemetry_topic_default] is True


def test_pre_sync_command_set_matches_schema_metadata() -> None:
    expected_names = {"rpc.pb.SystemService/LinkSync"}
    pre_sync_specs = {spec.name for spec in protocol.OPERATIONS if spec.pre_sync_allowed}
    assert expected_names == pre_sync_specs


def test_pw_services_integrity() -> None:
    """Verify application, transfer, and metric descriptors are registered."""
    assert len(protocol.PW_SERVICES) >= 6
    for service in protocol.PW_SERVICES:
        assert len(service.methods) > 0

    transfer = protocol.PW_SERVICES["pw.transfer.Transfer"]
    methods = {method.name: method for method in transfer.methods}
    assert set(methods) == {"Read", "Write", "GetResourceStatus"}
    assert methods["Read"].type.name == "BIDIRECTIONAL_STREAMING"
    assert methods["Write"].type.name == "BIDIRECTIONAL_STREAMING"
    assert methods["GetResourceStatus"].type.name == "UNARY"

    metric_service = protocol.PW_SERVICES["pw.metric.proto.MetricService"]
    metric_methods = {method.name: method for method in metric_service.methods}
    assert set(metric_methods) == {"Get"}
    assert metric_methods["Get"].type.name == "SERVER_STREAMING"


def test_pw_transfer_service_resolves_through_daemon_rpc_client() -> None:
    """Verify the daemon's generated Pigweed client can resolve upstream pw_transfer methods."""
    from pw_rpc import callback_client
    from pw_rpc.client import Client as PwRpcClient
    from pw_rpc.descriptors import Channel as PwRpcChannel

    client = PwRpcClient(
        cast(Any, callback_client).Impl(),
        [PwRpcChannel(protocol.HDLC_ADDRESS_RPC, lambda _packet: None)],
        protocol.PW_SERVICES,
    )
    transfer_service = client.channel(protocol.HDLC_ADDRESS_RPC).rpcs.pw.transfer.Transfer
    assert callable(transfer_service.Read.invoke)
    assert callable(transfer_service.Write.invoke)
    assert callable(transfer_service.GetResourceStatus.invoke)


def test_operation_specs_multidimensional_integrity() -> None:
    """Verify that every operation has a canonical OperationSpec matching Protobuf descriptors."""
    assert len(protocol.OPERATIONS) >= 30
    for spec in protocol.OPERATIONS:
        assert protocol.get_operation(spec.name) is spec
        if spec.service_id is not None and spec.method_id is not None:
            assert protocol.get_operation((spec.service_id, spec.method_id)) is spec
        if spec.request_type not in (None, mcu_wire_pb2.SubscribeRequest, mcu_wire_pb2.Empty):
            assert spec.pb_class is not None
            assert spec.pb_class is spec.request_type
            msg_spec = protocol.get_operation(spec.pb_class)
            assert msg_spec is not None
            assert msg_spec.pb_class is spec.pb_class
            assert protocol.get_operation(spec.pb_class.DESCRIPTOR.name) is None
        elif spec.request_type in (mcu_wire_pb2.SubscribeRequest, mcu_wire_pb2.Empty):
            assert spec.pb_class is None


def test_runtime_config_defaults_reference_canonical_metadata() -> None:
    fields = config_schema_pb2.RuntimeConfig.DESCRIPTOR.fields_by_name
    expected_references = {
        "serial_baud": "constants.default_baudrate",
        "serial_safe_baud": "constants.default_safe_baudrate",
        "cloud_port": "constants.default_cloud_port",
        "topic_prefix": "cloud_defaults.default_topic_prefix",
        "console_queue_limit_bytes": "constants.default_console_queue_limit_bytes",
        "serial_handshake_fatal_failures": "constants.default_serial_handshake_fatal_failures",
        "process_max_output_bytes": "constants.default_process_max_output_bytes",
    }
    for field_name, reference in expected_references.items():
        options = fields[field_name].GetOptions()
        assert options.HasExtension(config_schema_pb2.config_default_ref)
        assert options.Extensions[config_schema_pb2.config_default_ref] == reference
        assert not options.HasExtension(config_schema_pb2.config_default)

    assert protocol.RUNTIME_CONFIG_DEFAULTS["serial_baud"] == protocol.DEFAULT_BAUDRATE
    assert protocol.RUNTIME_CONFIG_DEFAULTS["serial_safe_baud"] == protocol.DEFAULT_SAFE_BAUDRATE
    assert protocol.RUNTIME_CONFIG_DEFAULTS["cloud_port"] == protocol.DEFAULT_CLOUD_PORT
    assert protocol.RUNTIME_CONFIG_DEFAULTS["topic_prefix"] == protocol.CLOUD_DEFAULT_TOPIC_PREFIX
    assert protocol.RUNTIME_CONFIG_DEFAULTS["reconnect_delay"] == protocol.DEFAULT_RECONNECT_DELAY
    assert protocol.RUNTIME_CONFIG_DEFAULTS["console_queue_limit_bytes"] == protocol.DEFAULT_CONSOLE_QUEUE_LIMIT_BYTES
    assert (
        protocol.RUNTIME_CONFIG_DEFAULTS["serial_handshake_fatal_failures"]
        == protocol.DEFAULT_SERIAL_HANDSHAKE_FATAL_FAILURES
    )
    assert protocol.RUNTIME_CONFIG_DEFAULTS["process_max_output_bytes"] == protocol.DEFAULT_PROCESS_MAX_OUTPUT_BYTES


def test_spi_config_uses_canonical_enums() -> None:
    fields = mcu_wire_pb2.SpiConfig.DESCRIPTOR.fields_by_name
    assert fields["bit_order"].type == FieldDescriptor.TYPE_ENUM
    assert fields["bit_order"].enum_type is not None
    assert fields["bit_order"].enum_type.name == "SpiBitOrder"
    assert fields["data_mode"].type == FieldDescriptor.TYPE_ENUM
    assert fields["data_mode"].enum_type is not None
    assert fields["data_mode"].enum_type.name == "SpiDataMode"
    assert {value.name: value.number for value in fields["data_mode"].enum_type.values} == {
        "SPI_DATA_MODE_0": 0,
        "SPI_DATA_MODE_1": 4,
        "SPI_DATA_MODE_2": 8,
        "SPI_DATA_MODE_3": 12,
    }


@given(
    data_mode=st.sampled_from(
        [
            mcu_wire_pb2.SpiDataMode.SPI_DATA_MODE_0,
            mcu_wire_pb2.SpiDataMode.SPI_DATA_MODE_1,
            mcu_wire_pb2.SpiDataMode.SPI_DATA_MODE_2,
            mcu_wire_pb2.SpiDataMode.SPI_DATA_MODE_3,
        ]
    )
)
def test_spi_data_modes_round_trip(data_mode: mcu_wire_pb2.SpiDataMode.ValueType) -> None:
    restored = mcu_wire_pb2.SpiConfig.FromString(mcu_wire_pb2.SpiConfig(data_mode=data_mode).SerializeToString())
    assert restored.data_mode == data_mode


@given(
    channel_id=st.integers(min_value=0, max_value=0xFFFFFFFF),
    service_id=st.integers(min_value=0, max_value=0xFFFFFFFF),
    method_id=st.integers(min_value=0, max_value=0xFFFFFFFF),
    call_id=st.integers(min_value=0, max_value=0xFFFFFFFF),
    payload=st.binary(max_size=128),
)
def test_rpc_envelope_strong_typing(
    channel_id: int, service_id: int, method_id: int, call_id: int, payload: bytes
) -> None:
    """SIL-2: Verify Pigweed RpcPacket fields and roundtrip serialization."""
    from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket

    type_field = RpcPacket.DESCRIPTOR.fields_by_name["type"]
    assert type_field.type == FieldDescriptor.TYPE_ENUM
    assert type_field.enum_type is not None
    assert type_field.enum_type.name == "PacketType"

    packet = RpcPacket(
        type=PacketType.REQUEST,
        channel_id=channel_id,
        service_id=service_id,
        method_id=method_id,
        call_id=call_id,
        payload=payload,
    )
    restored = RpcPacket()
    restored.ParseFromString(packet.SerializeToString())
    assert (restored.type, restored.channel_id, restored.service_id, restored.method_id, restored.call_id) == (
        PacketType.REQUEST,
        channel_id,
        service_id,
        method_id,
        call_id,
    )
    assert restored.payload == payload


def test_mcubridge_options_cleanliness() -> None:
    """SIL-2: Verify protocol options files have no orphaned DataFormats definitions."""
    protocol_dir = Path(__file__).resolve().parent.parent.parent / "tools" / "protocol"
    options_files = list(protocol_dir.glob("*.options"))
    assert options_files
    for opt_path in options_files:
        content = opt_path.read_text(encoding="utf-8")
        assert "DataFormats" not in content
        assert "data_formats" not in content


def _mock_empty_findings() -> list[str]:
    return []


@pytest.mark.timeout(180)
@pytest.mark.xdist_group("repo_audit")
def test_codebase_auditor_cli_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """MIL-SPEC: Verify codebase auditor CLI command runs and passes 100% cleanly."""
    if not codebase_auditor.shutil.which("semgrep"):
        monkeypatch.setattr(codebase_auditor, "audit_semgrep", _mock_empty_findings)
    if not codebase_auditor.shutil.which("buf"):
        monkeypatch.setattr(codebase_auditor, "audit_proto_integrity", _mock_empty_findings)

    result = runner.invoke(app, [])
    error_msg = f"Codebase auditor failed: stdout={result.stdout}, exception={result.exception}"
    assert result.exit_code == 0, error_msg
    if codebase_auditor.shutil.which("buf"):
        assert "Auditing Protobuf definitions..." in result.stdout
    assert "No violations or shims found!" in result.stdout


def test_constants_completeness() -> None:
    assert protocol.PROTOCOL_VERSION == 2


def test_retired_eeprom_transfer_contract_is_absent() -> None:
    """ADR-0009: EEPROM application storage is not a protocol or authorization surface."""
    service_names = {service.name for service in protocol.PW_SERVICES}
    assert not any(name.rsplit(".", 1)[-1] == "EepromService" for name in service_names)
    assert not hasattr(cloud_gateway_pb2, "EepromSyncRequest")
    authorization_fields = config_schema_pb2.TopicAuthorization.DESCRIPTOR.fields_by_name
    assert "eeprom_read" not in authorization_fields
    assert "eeprom_write" not in authorization_fields
    for message in config_schema_pb2.DESCRIPTOR.message_types_by_name.values():
        assert "eeprom_transfer_resource_id" not in message.fields_by_name
        assert "eeprom_resource_max_bytes" not in message.fields_by_name


def test_proto_dispatch_handlers_ssot() -> None:
    """SIL-2: Verify dispatch tables and action routes are derived from .proto SSOT."""
    import operator
    from mcubridge.services.runtime import BridgeService

    # ADR-0007 defines cloud authorization and FileSystemService upload.
    # ADR-0008 retires FileSystemService/Write; ADR-0009 removes EepromService.
    assert len(BridgeService.LOCAL_RPC_HANDLERS) == 18
    assert "rpc.pb.FileSystemService/Write" not in BridgeService.LOCAL_RPC_HANDLERS
    assert "rpc.pb.EepromService/Read" not in BridgeService.LOCAL_RPC_HANDLERS
    assert "rpc.pb.EepromService/Write" not in BridgeService.LOCAL_RPC_HANDLERS
    for name, handler_path in BridgeService.LOCAL_RPC_HANDLERS.items():
        assert isinstance(name, str)
        assert name in protocol.BY_NAME
        root_attr = handler_path.split(".", 1)[0]
        assert hasattr(BridgeService, root_attr) or root_attr in ("handshake", "gpio", "clock_sync")
        assert callable(operator.attrgetter(root_attr))

    assert len(protocol.PW_SERVICES) >= 10
    for svc in protocol.PW_SERVICES:
        assert svc.name
        assert svc.id
        for m in svc.methods:
            assert m.name
            assert m.id
            assert m.request_type is not None
            assert m.response_type is not None

    assert callable(BridgeService.execute_rpc)


def test_hardware_options_completeness_ssot() -> None:
    """SIL-2: Verify all Hardware fields in config_schema.proto are > 0 and C++ headers delegate to SSoT."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    hw_opts = config_schema_pb2.Hardware.DESCRIPTOR.file.GetOptions().Extensions[config_schema_pb2.hardware]
    zero_fields = [f.name for f in config_schema_pb2.Hardware.DESCRIPTOR.fields if getattr(hw_opts, f.name) <= 0]
    assert zero_fields == [], f"Hardware option fields with zero/unset values: {zero_fields}"

    rpc_hw_header = (repo_root / "mcubridge-library-arduino/src/protocol/rpc_hw_config.h").read_text(encoding="utf-8")
    assert "= 0U;" not in rpc_hw_header
    assert "= 0UL;" not in rpc_hw_header

    bridge_cfg = (repo_root / "mcubridge-library-arduino/src/config/bridge_config.h").read_text(encoding="utf-8")
    assert "bridge::config::MAX_MAILBOX_QUEUE_SIZE" in bridge_cfg

    mailbox_hdr = (repo_root / "mcubridge-library-arduino/src/services/Mailbox.h").read_text(encoding="utf-8")
    assert "bridge::config::MAX_MAILBOX_QUEUE_SIZE" in mailbox_hdr
    assert "rpc::MAX_PAYLOAD_SIZE" in mailbox_hdr


def test_default_configuration_centralization_ssot() -> None:
    """SIL-2: Verify OpenWrt scripts, LuCI Web UI, and Cloud Gateway consume defaults from SSoT artifacts."""
    from tools.audit.validate_luci import validate_luci_app

    repo_root = Path(__file__).resolve().parent.parent.parent

    shell_consumers = [
        repo_root / "3_install.sh",
        repo_root / "mcubridge/mcubridge.init",
        repo_root / "mcubridge/uci-defaults/99-mcubridge-defaults",
    ]
    for script_path in shell_consumers:
        content = script_path.read_text(encoding="utf-8")
        assert "defaults.sh" in content, f"{script_path.name} must source defaults.sh"
        assert "MCUBRIDGE_DEFAULT_" in content, f"{script_path.name} must use MCUBRIDGE_DEFAULT_* variables"

    install_content = (repo_root / "3_install.sh").read_text(encoding="utf-8")
    assert "\nDEFAULT_SERIAL_RESPONSE_TIMEOUT=" not in install_content
    assert "0.75" not in install_content

    gateway_content = (repo_root / "mcubridge-gateway-cpp/src/gateway_main.cc").read_text(encoding="utf-8")
    assert "8443" in gateway_content
    assert "8843" not in gateway_content

    assert validate_luci_app(repo_root) == 0


def test_mcu_wire_options_and_telemetry_contract_ssot() -> None:
    """SIL-2: Verify mcu_wire.options bounds and gateway_control.proto TelemetryReport match SSoT."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    options_text = (repo_root / "tools/protocol/mcu_wire.options").read_text(encoding="utf-8")
    parsed_limits: dict[tuple[str, str], int] = {}
    parsed_counts: dict[tuple[str, str], int] = {}
    parsed_callbacks: set[tuple[str, str]] = set()
    for line in options_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(
            r"^rpc\.pb\.(\w+)\.(\w+)\s+(?:max_(size|count):(\d+)|type:(FT_CALLBACK))$",
            stripped,
        )
        assert match is not None, f"Unexpected mcu_wire.options entry: {stripped}"
        msg_name, field_name, option_kind, value_str, callback_type = match.groups()
        msg_desc = mcu_wire_pb2.DESCRIPTOR.message_types_by_name.get(msg_name)
        assert msg_desc is not None, f"mcu_wire.options references unknown message: {msg_name}"
        field_desc = msg_desc.fields_by_name.get(field_name)
        assert field_desc is not None, f"mcu_wire.options references unknown field: {msg_name}.{field_name}"
        if callback_type is not None:
            assert (msg_name, field_name) == ("DatastorePut", "value")
            assert field_desc.type == FieldDescriptor.TYPE_BYTES
            parsed_callbacks.add((msg_name, field_name))
            continue

        value = int(value_str)
        assert value > 0, f"{option_kind} must be positive for {msg_name}.{field_name}"
        if option_kind == "size":
            assert field_desc.type in (
                FieldDescriptor.TYPE_BYTES,
                FieldDescriptor.TYPE_STRING,
            ), f"mcu_wire.options max_size applied to non-bytes/string field: {msg_name}.{field_name}"
            parsed_limits[(msg_name, field_name)] = value
        else:
            assert (
                field_desc.label == FieldDescriptor.LABEL_REPEATED
            ), f"mcu_wire.options max_count applied to non-repeated field: {msg_name}.{field_name}"
            parsed_counts[(msg_name, field_name)] = value

    assert parsed_callbacks == {("DatastorePut", "value")}

    assert parsed_limits[("LinkSync", "nonce")] == protocol.HANDSHAKE_NONCE_LENGTH
    assert parsed_limits[("LinkSync", "tag")] == protocol.HANDSHAKE_TAG_LENGTH
    assert parsed_limits[("LinkSync", "mcu_nonce")] == protocol.HANDSHAKE_NONCE_LENGTH
    assert parsed_counts[("DaemonMetrics", "mcu_pigweed_metrics")] == 32

    from mcubridge.protocol.gateway import gateway_control_pb2

    assert "TelemetryReport" not in cloud_gateway_pb2.DESCRIPTOR.message_types_by_name
    report_fields = {
        field.name: field.number
        for field in gateway_control_pb2.TelemetryReport.DESCRIPTOR.fields
        if field.name != "captured_at_unix_ms"
    }
    snapshot_fields = {
        field.name: field.type
        for field in gateway_control_pb2.TelemetrySnapshotResponse.DESCRIPTOR.fields
        if field.name != "captured_at_unix_ms"
    }
    report_types = {field.name: field.type for field in gateway_control_pb2.TelemetryReport.DESCRIPTOR.fields}
    assert report_fields == {
        "daemon_metrics_blob": 1,
        "system_status_blob": 2,
        "bridge_snapshot_blob": 3,
        "handshake_snapshot_blob": 4,
        "event_topic": 5,
        "event_blob": 6,
    }
    assert snapshot_fields == report_types
