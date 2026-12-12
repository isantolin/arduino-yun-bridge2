import subprocess
from pathlib import Path

import pytest

from tools.protocol import generate


def test_incremental_build_invalidates_changed_inputs_and_missing_outputs(tmp_path: Path) -> None:
    proto_dir = tmp_path / "tools" / "protocol"
    template_dir = proto_dir / "templates"
    template_dir.mkdir(parents=True)
    input_files = {
        proto_dir / "mcubridge.proto": 'syntax = "proto3";\n',
        proto_dir / "BUILD.bazel": "filegroup(name='protocol')\n",
        tmp_path / "MODULE.bazel": "module(name='test')\n",
        tmp_path / "MODULE.bazel.lock": '{"lockFileVersion":1}\n',
        proto_dir / "mcubridge.options": "mcubridge.Message max_size:64\n",
        template_dir / "protocol.py.j2": "{{ protocol_version }}\n",
        tmp_path / "VERSION": "2.1.0\n",
    }
    for path, content in input_files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    args = generate.GenerationArgs(
        spec=proto_dir / "mcubridge.proto",
        cpp=tmp_path / "out" / "cpp" / "rpc_protocol.h",
        py=tmp_path / "out" / "python" / "protocol.py",
        py_client=tmp_path / "out" / "client" / "protocol_client.py",
    )
    up_to_date, hash_file, current_hash = generate.check_incremental_build(
        args,
        "2.1.0",
        repo_root=tmp_path,
    )
    assert not up_to_date

    outputs = generate.expected_generation_outputs(args, repo_root=tmp_path)
    assert outputs
    for output in outputs:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("generated\n", encoding="utf-8")
    hash_file.write_text(current_hash, encoding="utf-8")

    cached, _, _ = generate.check_incremental_build(args, "2.1.0", repo_root=tmp_path)
    assert cached

    for changed_input in (
        proto_dir / "mcubridge.options",
        proto_dir / "BUILD.bazel",
        template_dir / "protocol.py.j2",
    ):
        original_content = changed_input.read_text(encoding="utf-8")
        changed_input.write_text(original_content + "# changed\n", encoding="utf-8")
        invalidated, _, changed_hash = generate.check_incremental_build(
            args,
            "2.1.0",
            repo_root=tmp_path,
        )
        assert not invalidated
        assert changed_hash != current_hash
        changed_input.write_text(original_content, encoding="utf-8")
        restored, _, restored_hash = generate.check_incremental_build(
            args,
            "2.1.0",
            repo_root=tmp_path,
        )
        assert restored
        assert restored_hash == current_hash

    hash_file.write_text(current_hash, encoding="utf-8")
    outputs[0].unlink()
    missing_output, _, _ = generate.check_incremental_build(args, "2.1.0", repo_root=tmp_path)
    assert not missing_output


def test_bazel_protocol_outputs_are_staged_for_arduino_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proto_dir = tmp_path / "tools" / "protocol"
    bazel_bin = tmp_path / "bazel-bin"
    generated_root = bazel_bin / "tools" / "protocol"
    nanopb_files = [
        "config_schema.pb.h",
        "config_schema.pb.c",
        "mcu_wire.pb.h",
        "mcu_wire.pb.c",
        "mcu_wire.rpc.pb.h",
    ]
    python_files = [
        "config_schema_pb2.py",
        "config_schema_pb2.pyi",
        "mcu_wire_pb2.py",
        "mcu_wire_pb2.pyi",
        "cloud_gateway_pb2.py",
        "cloud_gateway_pb2.pyi",
        "gateway/gateway_control_pb2.py",
        "gateway/gateway_control_pb2.pyi",
    ]
    for name in nanopb_files:
        output = generated_root / name
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("# generated\n", encoding="utf-8")
    for name in python_files:
        output = generated_root / "py_proto" / name
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("# generated\n", encoding="utf-8")

    query_output = (
        "action 'NanopbProto'\n  Outputs: ["
        + ", ".join(f"bazel-out/k8-fastbuild/bin/tools/protocol/{name}" for name in nanopb_files)
        + "]\n"
    )

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "build":
            assert "--remote_download_outputs=all" in command
            assert "//tools/protocol:protocol_nanopb_compile_probe" in command
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[1] == "info":
            assert command[2] == "bazel-bin"
            return subprocess.CompletedProcess(command, 0, stdout=str(bazel_bin) + "\n", stderr="")
        if command[1] == "aquery":
            assert "--output=text" in command
            assert "--include_aspects" in command
            assert 'filter("^//tools/protocol:", ' in command[-1]
            assert "config_schema_nanopb" in command[-1]
            assert "mcu_wire_nanopb_rpc" in command[-1]
            assert " union " in command[-1]
            return subprocess.CompletedProcess(command, 0, stdout=query_output, stderr="")
        raise AssertionError(f"Unexpected Bazel command: {command}")

    monkeypatch.setattr(generate.subprocess, "run", fake_run)
    generate.run_bazel_protocol_generate(tmp_path, proto_dir)

    for name in nanopb_files + python_files:
        assert (proto_dir / name).is_file()
    assert (proto_dir / "gateway" / "__init__.py").is_file()


def test_render_bundle_emits_templates_and_relative_imports(tmp_path: Path) -> None:
    from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
    from mcubridge.protocol.gateway import gateway_control_pb2

    pb2_dir = tmp_path / "raw_py_proto"
    gw_dir = pb2_dir / "gateway"
    gw_dir.mkdir(parents=True)

    sources = {
        "config_schema_pb2.py": Path(config_schema_pb2.__file__),
        "mcu_wire_pb2.py": Path(mcu_wire_pb2.__file__),
        "cloud_gateway_pb2.py": Path(cloud_gateway_pb2.__file__),
    }
    for name, src_path in sources.items():
        raw = src_path.read_text(encoding="utf-8").replace("from . import ", "import ").replace("from .", "from ")
        (pb2_dir / name).write_text(raw, encoding="utf-8")
        (pb2_dir / f"{name}i").write_text("import config_schema_pb2\n", encoding="utf-8")

    gw_raw = (
        Path(gateway_control_pb2.__file__)
        .read_text(encoding="utf-8")
        .replace("from .. import ", "import ")
        .replace("from ..", "from ")
        .replace("from . import ", "import ")
        .replace("from .", "from ")
    )
    (gw_dir / "gateway_control_pb2.py").write_text(gw_raw, encoding="utf-8")
    (gw_dir / "gateway_control_pb2.pyi").write_text("import config_schema_pb2\n", encoding="utf-8")

    bundle_dir = tmp_path / "bundle"
    proto_file = generate.REPO_ROOT / "tools" / "protocol" / "cloud_gateway.proto"
    generate.render_bundle(bundle_dir, pb2_dir, proto_file, "2.8.9")

    assert (bundle_dir / "cpp" / "rpc_protocol.h").is_file()
    assert (bundle_dir / "cpp" / "rpc_hw_config.h").is_file()
    assert (bundle_dir / "uci" / "mcubridge").is_file()
    assert (bundle_dir / "uci" / "config_schema.json").is_file()
    assert (bundle_dir / "scripts" / "defaults.sh").is_file()
    daemon_dir = bundle_dir / "daemon" / "mcubridge" / "protocol"
    client_dir = bundle_dir / "client" / "mcubridge_client"
    assert (daemon_dir / "protocol.py").is_file()
    assert (client_dir / "protocol.py").is_file()
    assert (daemon_dir / "config_schema_pb2.py").is_file()
    assert (daemon_dir / "mcu_wire_pb2.py").is_file()
    assert (daemon_dir / "cloud_gateway_pb2.py").is_file()
    assert (daemon_dir / "gateway" / "__init__.py").is_file()
    daemon_protocol = (daemon_dir / "protocol.py").read_text(encoding="utf-8")
    client_protocol = (client_dir / "protocol.py").read_text(encoding="utf-8")
    assert "from mcubridge.protocol.topics import topic_path" in daemon_protocol
    assert "from mcubridge.protocol.topics import topic_path" in client_protocol
    assert "def topic_path(" not in daemon_protocol
    assert "def _topic_path(" not in client_protocol
    assert "from . import config_schema_pb2" in (daemon_dir / "mcu_wire_pb2.py").read_text(encoding="utf-8")
    assert "from .. import config_schema_pb2" in (daemon_dir / "gateway" / "gateway_control_pb2.pyi").read_text(
        encoding="utf-8"
    )
    assert not (client_dir / "mcu_wire_pb2.py").exists()
