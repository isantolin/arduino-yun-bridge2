from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st

from tools.protocol import generate
from packaging.version import Version
from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
from mcubridge.protocol.gateway import gateway_control_pb2


def test_bazel_sync_generated_protocol_covers_canonical_outputs() -> None:
    root_build = (generate.REPO_ROOT / "BUILD.bazel").read_text(encoding="utf-8")
    assert 'name = "sync_generated_protocol"' in root_build
    assert 'name = "sync_generated_protocol_scripts"' in root_build
    for expected_path in (
        "mcubridge-library-arduino/src/protocol/rpc_protocol.h",
        "mcubridge-library-arduino/src/protocol/rpc_hw_config.h",
        "mcubridge-library-arduino/src/protocol/config_schema.pb.h",
        "mcubridge-library-arduino/src/protocol/config_schema.pb.c",
        "mcubridge-library-arduino/src/protocol/mcu_wire.pb.h",
        "mcubridge-library-arduino/src/protocol/mcu_wire.pb.c",
        "mcubridge-library-arduino/src/protocol/mcu_wire.rpc.pb.h",
        "luci-app-mcubridge/root/etc/config/mcubridge",
        "luci-app-mcubridge/htdocs/luci-static/resources/view/mcubridge/config_schema.json",
        "mcubridge/scripts/defaults.sh",
        "mcubridge/mcubridge/protocol/protocol.py",
        "mcubridge/mcubridge/protocol/config_schema_pb2.py",
        "mcubridge/mcubridge/protocol/mcu_wire_pb2.py",
        "mcubridge/mcubridge/protocol/cloud_gateway_pb2.py",
        "mcubridge/mcubridge/protocol/gateway/__init__.py",
        "mcubridge/mcubridge/protocol/gateway/gateway_control_pb2.py",
        "mcubridge-client-examples/mcubridge_client/protocol.py",
    ):
        assert expected_path in root_build


@settings(max_examples=5, deadline=None)
@given(version=st.from_regex(r"[1-9]\.[0-9]\.[0-9]", fullmatch=True))
def test_render_bundle_emits_templates_and_relative_imports(version: str) -> None:
    tmp_ctx = tempfile.TemporaryDirectory()
    tmp_path = Path(tmp_ctx.name)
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
    generate.render_bundle(bundle_dir, pb2_dir, proto_file, version)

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

    tmp_ctx.cleanup()


# --- Consolidated from test_protocol_context_builder.py ---


@settings(max_examples=15)
@given(patch_ver=st.integers(min_value=0, max_value=99))
def test_build_protocol_context_contains_template_data(patch_ver: int) -> None:
    class _UnifiedProto:
        def __init__(self) -> None:
            for m in (config_schema_pb2, mcu_wire_pb2, cloud_gateway_pb2, gateway_control_pb2):
                for k in dir(m):
                    if not k.startswith("__"):
                        setattr(self, k, getattr(m, k))
            self.DESCRIPTOR = cloud_gateway_pb2.DESCRIPTOR

    spec = generate.load_spec_from_proto(
        generate.REPO_ROOT / "tools" / "protocol" / "cloud_gateway.proto",
        pb_module=_UnifiedProto(),
    )
    base = Version(generate.VERSION_PATH.read_text(encoding="utf-8").strip())
    version_str = f"{base.major}.{base.minor}.{patch_ver}"

    context = generate.build_protocol_context(spec, version_str)

    assert (context["v_major"], context["v_minor"], context["v_patch"]) == (
        base.major,
        base.minor,
        patch_ver,
    )
    assert {constant["name"] for constant in context["constants"]} >= {
        "FIRMWARE_VERSION_MAJOR",
        "FIRMWARE_VERSION_MINOR",
        "FIRMWARE_VERSION_PATCH",
    }
    assert context["python_constants"]
    assert context["client_constants"]
    assert context["runtime_config_fields"] == spec["runtime_config_fields"]
    assert context["operations"]
    assert {constant["name"]: constant["value"] for constant in context["python_handshake_constants"]}[
        "HANDSHAKE_HKDF_INFO_SESSION"
    ] == 'b"session-key-v2"'
