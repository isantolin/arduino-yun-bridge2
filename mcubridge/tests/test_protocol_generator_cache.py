import os
import subprocess
from pathlib import Path

import pytest

from tools.protocol import generate


def test_incremental_build_invalidates_changed_inputs_and_missing_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proto_dir = tmp_path / "tools" / "protocol"
    template_dir = proto_dir / "templates"
    template_dir.mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    bazel = fake_bin / "bazel"
    bazel.write_text(
        "#!/usr/bin/env python3\\n"
        "import sys\\n"
        "if sys.argv[1] == '--version':\\n"
        "    print('bazel 9.3.3')\\n"
        "else:\\n"
        "    raise SystemExit(2)\\n",
        encoding="utf-8",
    )
    bazel.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ["PATH"])
    input_files = {
        proto_dir / "mcubridge.proto": 'syntax = "proto3";\n',
        proto_dir / "buf.yaml": "version: v2\n",
        proto_dir / "BUILD.bazel": "filegroup(name='protocol')\\n",
        tmp_path / "MODULE.bazel": "module(name='test')\\n",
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



def test_bazel_protocol_outputs_are_staged_for_arduino_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proto_dir = tmp_path / "tools" / "protocol"
    proto_dir.mkdir(parents=True)
    generated_root = tmp_path / "bazel-out"
    outputs = {
        "//tools/protocol:config_schema_nanopb": ["config_schema.pb.h", "config_schema.pb.c"],
        "//tools/protocol:mcu_wire_nanopb": ["mcu_wire.pb.h", "mcu_wire.pb.c"],
        "//tools/protocol:mcu_wire_nanopb_rpc": ["mcu_wire.rpc.pb.h"],
        "//tools/protocol:config_schema_py_proto": ["config_schema_pb2.py", "config_schema_pb2.pyi"],
        "//tools/protocol:mcu_wire_py_proto": ["mcu_wire_pb2.py", "mcu_wire_pb2.pyi"],
        "//tools/protocol:cloud_gateway_py_proto": ["cloud_gateway_pb2.py", "cloud_gateway_pb2.pyi"],
        "//tools/protocol:gateway_control_py_proto": [
            "gateway_control_pb2.py",
            "gateway_control_pb2.pyi",
        ],
    }
    generated_paths: dict[str, list[Path]] = {}
    for label, names in outputs.items():
        label_dir = generated_root / label.removeprefix("//").replace(":", "_")
        label_dir.mkdir(parents=True)
        generated_paths[label] = []
        for name in names:
            path = label_dir / name
            path.write_text("# generated\\n", encoding="utf-8")
            generated_paths[label].append(path)

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "build":
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if command[1] == "cquery":
            label = command[-1]
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="\\n".join(str(path) for path in generated_paths[label]),
                stderr="",
            )
        raise AssertionError(f"Unexpected Bazel command: {command}")

    monkeypatch.setattr(generate.subprocess, "run", fake_run)
    generate.run_bazel_protocol_generate(tmp_path, proto_dir)

    for names in outputs.values():
        for name in names:
            target_dir = proto_dir / "gateway" if name.startswith("gateway_control_") else proto_dir
            assert (target_dir / name).is_file()
    assert (proto_dir / "gateway" / "__init__.py").is_file()
