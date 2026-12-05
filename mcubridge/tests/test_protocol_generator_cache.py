import os
from pathlib import Path

import pytest

from tools.protocol import generate


def test_incremental_build_invalidates_changed_inputs_and_missing_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proto_dir = tmp_path / "tools" / "protocol"
    template_dir = proto_dir / "templates"
    template_dir.mkdir(parents=True)
    execution_root = tmp_path / "bazel-execroot"
    pigweed_root = execution_root / "external" / "pigweed+"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    bazel = fake_bin / "bazel"
    bazel.write_text(
        "#!/usr/bin/env python3\\n"
        "import os, sys\\n"
        "if sys.argv[1] == 'query':\\n"
        "    print('external/pigweed+/pw_rpc/internal/packet.proto:1:1: source file')\\n"
        "elif sys.argv[1:3] == ['info', 'execution_root']:\\n"
        "    print(os.environ['FAKE_BAZEL_EXECUTION_ROOT'])\\n"
        "elif sys.argv[1] == '--version':\\n"
        "    print('bazel 9.3.3')\\n"
        "else:\\n"
        "    raise SystemExit(2)\\n",
        encoding="utf-8",
    )
    bazel.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_BAZEL_EXECUTION_ROOT", str(execution_root))
    input_files = {
        proto_dir / "mcubridge.proto": 'syntax = "proto3";\n',
        proto_dir / "buf.yaml": "version: v2\n",
        proto_dir / "buf.gen.yaml": "version: v2\n",
        proto_dir / "protoc_gen_mcu_rpc.py": "from pw_rpc import codegen_nanopb\n",
        proto_dir / "mcubridge.options": "mcubridge.Message max_size:64\n",
        tmp_path / ".github" / "actions" / "setup-protoc" / "action.yml": "name: setup-protoc\n",
        template_dir / "protocol.py.j2": "{{ protocol_version }}\n",
        tmp_path / "VERSION": "2.1.0\n",
        pigweed_root / "pw_rpc" / "internal" / "packet.proto": 'syntax = "proto3";\n',
        pigweed_root / "pw_protobuf" / "py" / "pw_protobuf" / "plugin.py": "def main(): ...\n",
        pigweed_root / "pw_rpc" / "py" / "pw_rpc" / "codegen_pwpb.py": "class Generator: ...\n",
        pigweed_root / "pw_codegen" / "py" / "pw_codegen" / "output.py": "class Output: ...\n",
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
        proto_dir / "buf.gen.yaml",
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
