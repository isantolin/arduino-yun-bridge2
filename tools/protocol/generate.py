#!/usr/bin/env python3
"""Protocol binding generator for MCU Bridge v2.

Architecture:
- Model: Strongly typed dataclasses representing the protocol spec.
- Jinja2: Declarative templates for C++ and Python outputs.

Copyright (C) 2025-2026 Ignacio Santolin and contributors
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final, cast

import black
import typer
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import MessageToDict
from jinja2 import Environment, FileSystemLoader
from packaging.version import Version
from pw_rpc.descriptors import Service

REQUIRED_DEPS = ["jinja2", "google.protobuf", "black", "typer", "packaging", "pw_rpc"]
MISSING_DEPS: list[str] = [dep for dep in REQUIRED_DEPS if importlib.util.find_spec(dep.split(".")[0]) is None]
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
TEMPLATE_DIR = Path(__file__).parent / "templates"
VERSION_PATH = REPO_ROOT / "VERSION"

if MISSING_DEPS:
    sys.stderr.write("ERROR: Missing Python dependencies required for protocol metadata generation.\n")
    sys.stderr.writelines(f"  - {dep} (Python)\n" for dep in MISSING_DEPS)
    sys.exit(1)


@dataclass(frozen=True, slots=True)
class ConfigFieldDef:
    name: str
    field_type: str
    default_value: Any
    raw_default: str
    description: str
    is_volatile: bool
    min_val: float | None
    max_val: float | None
    uci_option: str | None
    config_default_ref: str | None
    client_constant: bool


_message_to_dict: Final = functools.partial(
    MessageToDict, preserving_proto_field_name=True, always_print_fields_with_no_presence=True
)


def _format_cpp_digit(v: object) -> str:
    """Format integers >= 10'000 with C++14 digit separators. [SIL-2]"""
    return f"{v:_}".replace("_", "'") if isinstance(v, int) and abs(v) >= 10_000 else str(v)


_INT_CONV: tuple[str, Callable[[Any], Any]] = ("int", lambda v: int(v) if v is not None else 0)
_FLOAT_CONV: tuple[str, Callable[[Any], Any]] = ("float", lambda v: float(v) if v is not None else 0.0)
_FIELD_CONVERTERS: dict[int, tuple[str, Callable[[Any], Any]]] = {
    FieldDescriptor.TYPE_STRING: ("str", lambda v: str(v) if v is not None else ""),
    FieldDescriptor.TYPE_BYTES: ("bytes", lambda v: v.encode("utf-8") if isinstance(v, str) else (v or b"")),
    FieldDescriptor.TYPE_BOOL: ("bool", lambda v: str(v).lower() in ("true", "1", "yes") if v is not None else False),
    FieldDescriptor.TYPE_FLOAT: _FLOAT_CONV,
    FieldDescriptor.TYPE_DOUBLE: _FLOAT_CONV,
    FieldDescriptor.TYPE_INT32: _INT_CONV,
    FieldDescriptor.TYPE_INT64: _INT_CONV,
    FieldDescriptor.TYPE_UINT32: _INT_CONV,
    FieldDescriptor.TYPE_UINT64: _INT_CONV,
}


def _opt_ext(opts: Any, ext: Any, default: Any = None) -> Any:
    return opts.Extensions[ext] if opts.HasExtension(ext) else default


def _resolve_field_default(
    field_desc: Any, opts: Any, pb_module: Any, default_sources: dict[str, Any]
) -> tuple[Any, str | None]:
    has_literal, has_ref = opts.HasExtension(pb_module.config_default), opts.HasExtension(pb_module.config_default_ref)
    if has_literal and has_ref:
        raise ValueError(f"RuntimeConfig field '{field_desc.name}' has both default value and default reference")
    if not has_ref:
        return (opts.Extensions[pb_module.config_default] if has_literal else None), None
    reference = opts.Extensions[pb_module.config_default_ref]
    source_name, sep, field_name = reference.partition(".")
    source = default_sources.get(source_name)
    if not sep or not field_name or source is None or field_name not in source.DESCRIPTOR.fields_by_name:
        raise ValueError(f"Invalid RuntimeConfig default reference '{reference}'")
    return getattr(source, field_name), reference


def _load_runtime_config_fields(file_desc: Any, pb_module: Any) -> list[ConfigFieldDef]:
    all_descs = [file_desc, *file_desc.dependencies]
    rt_desc = next(
        (d.message_types_by_name["RuntimeConfig"] for d in all_descs if "RuntimeConfig" in d.message_types_by_name),
        None,
    )
    if not rt_desc:
        return []
    default_sources = {
        key: dep.GetOptions().Extensions[ext]
        for dep in all_descs
        for key, ext in (("constants", pb_module.constants), ("cloud_defaults", pb_module.cloud_defaults))
        if dep.GetOptions().HasExtension(ext)
    }
    fields: list[ConfigFieldDef] = []
    for fd in rt_desc.fields:
        opts = fd.GetOptions()
        cfg_default, default_ref = _resolve_field_default(fd, opts, pb_module, default_sources)
        if getattr(fd, "is_repeated", False) or getattr(fd, "label", None) == FieldDescriptor.LABEL_REPEATED:
            py_type, typed_val = "list", []
        elif fd.type in _FIELD_CONVERTERS:
            py_type, conv = _FIELD_CONVERTERS[fd.type]
            typed_val = conv(cfg_default)
        else:
            py_type, typed_val = "message", None
        fields.append(
            ConfigFieldDef(
                name=fd.name,
                field_type=py_type,
                default_value=typed_val,
                raw_default=str(cfg_default) if cfg_default is not None else "",
                description=_opt_ext(opts, pb_module.config_desc, ""),
                is_volatile=_opt_ext(opts, pb_module.config_volatile, False),
                min_val=_opt_ext(opts, pb_module.config_min),
                max_val=_opt_ext(opts, pb_module.config_max),
                uci_option=_opt_ext(opts, pb_module.uci_option),
                config_default_ref=default_ref,
                client_constant=_opt_ext(opts, pb_module.client_constant, False),
            )
        )
    return fields


def _format_py_const_val(py_name: str, py_type: str, val: Any) -> Any:
    if py_name == "FRAME_DELIMITER":
        return f"bytes([ {val} ])"
    if py_type == "float":
        return float(val)
    return f'b"{val}"' if py_type == "bytes" else f'"{val}"' if py_type == "str" else val


def _extract_pb_obj_consts(
    pb_obj: Any, pb_module: Any, *, collect_client: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    cpp_out: list[dict[str, Any]] = []
    py_out: list[dict[str, Any]] = []
    client_out: list[dict[str, Any]] = []
    for f in pb_obj.DESCRIPTOR.fields:
        fo, val = f.GetOptions(), getattr(pb_obj, f.name)
        if cpp_n := fo.Extensions[pb_module.cpp_name]:
            cpp_out.append({"name": cpp_n, "type": fo.Extensions[pb_module.cpp_type], "value": val})
        if py_n := fo.Extensions[pb_module.py_name]:
            py_t = fo.Extensions[pb_module.py_type]
            c_def = {"name": py_n, "type": py_t, "value": _format_py_const_val(py_n, py_t, val)}
            py_out.append(c_def)
            if collect_client and fo.Extensions[pb_module.client_constant]:
                client_out.append(c_def)
    return cpp_out, py_out, client_out


def _extract_constants_and_handshake(
    pb_module: Any, opts: Any, v_major: int, v_minor: int, v_patch: int
) -> dict[str, Any]:
    cpp_consts, py_consts, client_consts = _extract_pb_obj_consts(
        opts.Extensions[pb_module.constants], pb_module, collect_client=True
    )
    hw_cpp, hw_py, _ = _extract_pb_obj_consts(opts.Extensions[pb_module.hardware], pb_module)
    cpp_consts.extend(hw_cpp)
    py_consts.extend(hw_py)
    for n, v in (
        ("FIRMWARE_VERSION_MAJOR", v_major),
        ("FIRMWARE_VERSION_MINOR", v_minor),
        ("FIRMWARE_VERSION_PATCH", v_patch),
    ):
        cpp_consts.append({"name": n, "type": "uint8_t", "value": v})
        py_consts.append({"name": n, "type": "int", "value": v})
        client_consts.append({"name": n, "type": "int", "value": v})

    hs_opt = opts.Extensions[pb_module.handshake]
    hs_cpp, hs_py, _ = _extract_pb_obj_consts(hs_opt, pb_module)
    handshake_dict: dict[str, Any] = {}
    for key in ("hkdf_salt", "hkdf_info_auth", "hkdf_info_session", "hkdf_info_response", "hkdf_info_mcu_nonce"):
        raw_str: str = getattr(hs_opt, key)
        handshake_dict[key] = raw_str
        handshake_dict[f"{key}_bytes"] = ", ".join(f"0x{ord(c):02X}" for c in raw_str)
        handshake_dict[f"{key}_len"] = len(raw_str)
    return {
        "constants": cpp_consts,
        "python_constants": py_consts,
        "client_constants": client_consts,
        "v_major": v_major,
        "v_minor": v_minor,
        "v_patch": v_patch,
        "handshake_constants": hs_cpp,
        "python_handshake_constants": hs_py,
        "handshake": handshake_dict,
    }


def _extract_payloads_and_actions(pb_module: Any, _all_descs: list[Any], opts: Any) -> dict[str, Any]:
    return {
        "ubus_methods": [
            {"name": m.name, "description": m.description, "args": [{"name": a.name, "type": a.type} for a in m.args]}
            for m in opts.Extensions[pb_module.ubus_methods]
        ],
        "daemon_tasks": [
            {
                "name": t.name,
                "handler": t.handler,
                "critical": t.critical,
                "fatal_exception": t.fatal_exception,
                "condition_property": t.condition_property,
                "description": t.description,
            }
            for t in opts.Extensions[pb_module.daemon_tasks]
        ],
    }


def _resolve_pb_module_name(name: str, pb_module: Any) -> str | None:
    for attr, prefix in (
        ("_wire_mod", "mcu_wire_pb2"),
        ("_cloud_mod", "cloud_gateway_pb2"),
        ("_cfg_mod", "config_schema_pb2"),
    ):
        if (mod := getattr(pb_module, attr, None)) is not None and hasattr(mod, name):
            return f"{prefix}.{name}"
    return f"mcu_wire_pb2.{name}" if hasattr(pb_module, name) else None


def _build_mcu_operation(mcu_method: dict[str, Any]) -> dict[str, Any]:
    op: dict[str, Any] = {k: mcu_method[k] for k in ("name", "service_name", "method_name")}
    for key in ("cloud_topic", "auth_field"):
        if mcu_method.get(key):
            op[key] = mcu_method[key]
    if mcu_method.get("pre_sync_allowed"):
        op["pre_sync_allowed"] = True
    return op


def _build_topic_or_payload_op(
    name: str, pb_module: Any, *, cloud_topic: str | None, blob_field: str | None
) -> dict[str, Any]:
    op: dict[str, Any] = {"name": name}
    if cloud_topic:
        op["cloud_topic"] = cloud_topic
    if (mod_name := _resolve_pb_module_name(name, pb_module)) is not None:
        op["pb_class"] = mod_name
    if blob_field:
        op["metrics_blob_field"] = blob_field
    return op


def _build_operations_catalog(
    mcu_methods: list[dict[str, Any]], msg_topics: dict[str, str], telem_map: dict[str, str], pb_module: Any
) -> list[dict[str, Any]]:
    operations = [_build_mcu_operation(m) for m in mcu_methods]
    seen = {op["name"] for op in operations}
    for msg_name, topic in msg_topics.items():
        if msg_name not in seen:
            blob_field = next((bf for tm, bf in telem_map.items() if tm in topic), None)
            operations.append(_build_topic_or_payload_op(msg_name, pb_module, cloud_topic=topic, blob_field=blob_field))
            seen.add(msg_name)
    return operations


def _extract_operations_context(pb_module: Any, all_descs: list[Any], opts: Any) -> dict[str, Any]:
    payload_ctx = _extract_payloads_and_actions(pb_module, all_descs, opts)
    telem_map: dict[str, str] = {}
    default_telem: str | None = None
    for f in pb_module.TelemetryReport.DESCRIPTOR.fields:
        fo = f.GetOptions()
        if fo.HasExtension(pb_module.telemetry_topic_match):
            telem_map[fo.Extensions[pb_module.telemetry_topic_match]] = f.name
        elif fo.HasExtension(pb_module.telemetry_topic_default):
            default_telem = f.name

    msg_topics = {
        m_name: m_desc.GetOptions().Extensions[pb_module.msg_cloud_topic]
        for d in all_descs
        for m_name, m_desc in d.message_types_by_name.items()
        if m_desc.GetOptions().HasExtension(pb_module.msg_cloud_topic)
    }
    excluded = ("GatewayControl", "EdgeControl", "DeviceTelemetry")
    mcu_methods: list[dict[str, Any]] = [
        {
            "name": f"{svc.full_name}/{md.name}",
            "service_name": svc.full_name,
            "method_name": md.name,
            "input_type": md.input_type.full_name,
            "output_type": md.output_type.full_name,
            "auth_field": _opt_ext(md.GetOptions(), pb_module.auth_field, ""),
            "cloud_topic": _opt_ext(md.GetOptions(), pb_module.cloud_topic, ""),
            "pre_sync_allowed": bool(_opt_ext(md.GetOptions(), pb_module.pre_sync_allowed, False)),
            "description": _opt_ext(md.GetOptions(), pb_module.method_description, ""),
        }
        for d in all_descs
        for s_desc in d.services_by_name.values()
        if s_desc.name not in excluded
        for svc in (Service.from_descriptor(s_desc),)
        for md in s_desc.methods
    ]
    return {
        "operations": _build_operations_catalog(mcu_methods, msg_topics, telem_map, pb_module),
        "message_topics": msg_topics,
        "telemetry_topic_field_map": telem_map,
        "telemetry_default_field": default_telem,
        "ubus_methods": payload_ctx["ubus_methods"],
        "daemon_tasks": payload_ctx["daemon_tasks"],
    }


def _extract_runtime_config_context(pb_module: Any, opts: Any, py_consts: list[dict[str, Any]]) -> dict[str, Any]:
    cfg_fields = _load_runtime_config_fields(pb_module.DESCRIPTOR, pb_module)
    cfg_names = {c["name"] for c in py_consts}
    rt_consts = [
        {
            "name": f"DEFAULT_{f.name.upper()}",
            "type": f.field_type,
            "value": _format_py_const_val(
                f.name, f.field_type, f.raw_default if f.field_type == "bytes" else f.default_value
            ),
        }
        for f in cfg_fields
        if f.default_value is not None
        and f.raw_default != ""
        and f.field_type != "list"
        and f.config_default_ref is None
        and f"DEFAULT_{f.name.upper()}" not in cfg_names
    ]
    cl_rt_consts = [
        {"name": f"DEFAULT_{f.name.upper()}", "type": f.field_type, "value": f.default_value}
        for f in cfg_fields
        if f.client_constant and f.default_value is not None
    ]
    status_reasons = _message_to_dict(opts.Extensions[pb_module.status_reasons])
    for f in pb_module.StatusReasons.DESCRIPTOR.fields:
        status_reasons.setdefault(f.name, f.name)
    return {
        "runtime_config_constants": rt_consts,
        "client_runtime_config_constants": cl_rt_consts,
        "runtime_config_fields": cfg_fields,
        "architectures": {a.name: a.value for a in opts.Extensions[pb_module.architectures]},
        "cloud_defaults": _message_to_dict(opts.Extensions[pb_module.cloud_defaults]),
        "status_reasons": status_reasons,
        "spi_bit_orders": [{"name": v.name, "value": v.number} for v in pb_module.SpiBitOrder.DESCRIPTOR.values],
        "spi_data_modes": [{"name": v.name, "value": v.number} for v in pb_module.SpiDataMode.DESCRIPTOR.values],
        "hardware": _message_to_dict(opts.Extensions[pb_module.hardware]),
    }


def build_protocol_context(spec_or_pb: Any, version: str) -> dict[str, Any]:
    parsed = Version(version)
    target: object = spec_or_pb
    pb_module: Any = cast(dict[str, Any], target).get("pb_module", target) if isinstance(target, dict) else target
    all_descs: list[Any] = [pb_module.DESCRIPTOR, *pb_module.DESCRIPTOR.dependencies]
    opts: Any = next(d.GetOptions() for d in all_descs if d.GetOptions().HasExtension(pb_module.constants))
    consts_ctx = _extract_constants_and_handshake(pb_module, opts, parsed.major, parsed.minor, parsed.micro)
    return (
        consts_ctx
        | _extract_operations_context(pb_module, all_descs, opts)
        | _extract_runtime_config_context(pb_module, opts, consts_ctx["python_constants"])
    )


def load_spec_from_proto(
    proto_path: Path, pb_module: Any = None, *, python_module_dir: Path | None = None
) -> dict[str, Any]:
    if pb_module is None:
        proto_dir = str(python_module_dir or proto_path.parent)
        if proto_dir not in sys.path:
            sys.path.insert(0, proto_dir)
        for mod_name in (
            "config_schema_pb2",
            "mcu_wire_pb2",
            "cloud_gateway_pb2",
            "gateway",
            "gateway.gateway_control_pb2",
        ):
            sys.modules.pop(mod_name, None)
        cfg_mod = importlib.import_module("config_schema_pb2")
        wire_mod = importlib.import_module("mcu_wire_pb2")
        cloud_mod = importlib.import_module("cloud_gateway_pb2")
        gw_mod = importlib.import_module("gateway.gateway_control_pb2")

        class _UnifiedProto:
            def __init__(self) -> None:
                self._wire_mod, self._cloud_mod, self._cfg_mod, self._gw_mod = wire_mod, cloud_mod, cfg_mod, gw_mod
                for m in (cfg_mod, wire_mod, cloud_mod, gw_mod):
                    for k in dir(m):
                        if not k.startswith("__"):
                            setattr(self, k, getattr(m, k))
                self.DESCRIPTOR = cloud_mod.DESCRIPTOR

        pb_module = _UnifiedProto()
    ctx = build_protocol_context(pb_module, "0.0.0")
    return {
        "operations": ctx["operations"],
        "runtime_config_fields": ctx["runtime_config_fields"],
        "pb_module": pb_module,
        "spec_context": ctx,
    }


class JinjaGenerator:
    def __init__(self) -> None:
        self.env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), keep_trailing_newline=True)
        cast(dict[str, Any], self.env.filters)["cpp_digits"] = _format_cpp_digit

    def render_template(
        self,
        template_name: str,
        context: dict[str, Any],
        out_path: Path,
        *,
        create_parent: bool = False,
        executable: bool = False,
        format_python: bool = False,
    ) -> None:
        if create_parent:
            out_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = self.env.get_template(template_name).render(**context)
        if format_python or out_path.suffix in (".py", ".pyi"):
            rendered = black.format_str(rendered, mode=black.Mode())
        if not out_path.is_file() or out_path.read_text(encoding="utf-8") != rendered:
            out_path.write_text(rendered, encoding="utf-8")
        if executable:
            out_path.chmod(0o755)


def _relativize_pb2_imports(text: str, modules: str, dots: str) -> str:
    text = re.sub(rf"^import ({modules})\b", rf"from {dots} import \1", text, flags=re.MULTILINE)
    return re.sub(rf"^from ({modules})\b", rf"from {dots}\1", text, flags=re.MULTILINE)


def _sanitize_pb2(text: str) -> str:
    return _relativize_pb2_imports(text, "config_schema_pb2|mcu_wire_pb2|cloud_gateway_pb2|gateway_control_pb2", ".")


def _sanitize_gateway_pb2(text: str) -> str:
    text = _relativize_pb2_imports(text, "config_schema_pb2|mcu_wire_pb2|cloud_gateway_pb2", "..")
    return _relativize_pb2_imports(text, "gateway_control_pb2", ".")


def _dispatch_generated_file(
    src: Path,
    targets: list[Path | None],
    transform: Callable[[str], str] | None = None,
    dest_name: str | None = None,
    *,
    remove_src: bool = True,
) -> None:
    if not src.exists():
        raise FileNotFoundError(f"Expected generated protocol artifact is missing: {src}")
    data = transform(src.read_text(encoding="utf-8")).encode("utf-8") if transform else src.read_bytes()
    out_name = dest_name or src.name
    for target_dir in filter(None, targets):
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / out_name
        if not target.is_file() or target.read_bytes() != data:
            target.write_bytes(data)
    if remove_src:
        src.unlink(missing_ok=True)


def _dispatch_py_bindings(src_dir: Path, target_dir: Path, *, remove_src: bool = True) -> None:
    """Place the generated Python bindings in the canonical mcubridge.protocol package."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for stem in ("config_schema", "mcu_wire", "cloud_gateway"):
        for suffix in (".py", ".pyi"):
            _dispatch_generated_file(
                src_dir / f"{stem}_pb2{suffix}", [target_dir], _sanitize_pb2, remove_src=remove_src
            )
    gateway_dir = target_dir / "gateway"
    gateway_dir.mkdir(parents=True, exist_ok=True)
    for suffix in (".py", ".pyi"):
        _dispatch_generated_file(
            src_dir / "gateway" / f"gateway_control_pb2{suffix}",
            [gateway_dir],
            _sanitize_gateway_pb2,
            remove_src=remove_src,
        )
    (gateway_dir / "__init__.py").write_text('"""Generated Gateway protobuf package."""\n', encoding="utf-8")


def _build_template_contexts(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "common": context,
        "python": context
        | {"constants": context["python_constants"], "handshake_constants": context["python_handshake_constants"]},
        "client": context | {"constants": context["client_constants"]},
    }


def render_bundle(bundle_dir: Path, pb2_dir: Path, proto_file: Path, version: str) -> None:
    """Render templates and sanitized Python bindings into a Bazel output bundle."""
    context = build_protocol_context(load_spec_from_proto(proto_file, python_module_dir=pb2_dir), version)
    template_contexts, gen = _build_template_contexts(context), JinjaGenerator()
    daemon_dir, client_dir = (
        bundle_dir / "daemon" / "mcubridge" / "protocol",
        bundle_dir / "client" / "mcubridge_client",
    )
    _dispatch_py_bindings(pb2_dir, daemon_dir, remove_src=False)
    for tpl, ctx_key, dst, exe, is_py in (
        ("rpc_protocol.h.j2", "common", bundle_dir / "cpp" / "rpc_protocol.h", False, False),
        ("rpc_hw_config.h.j2", "common", bundle_dir / "cpp" / "rpc_hw_config.h", False, False),
        ("protocol.py.j2", "python", daemon_dir / "protocol.py", False, True),
        ("protocol_client.py.j2", "client", client_dir / "protocol.py", False, True),
        ("mcubridge_uci.j2", "common", bundle_dir / "uci" / "mcubridge", False, False),
        ("config_schema_json.j2", "common", bundle_dir / "uci" / "config_schema.json", False, False),
        ("defaults_sh.j2", "common", bundle_dir / "scripts" / "defaults.sh", True, False),
    ):
        gen.render_template(
            tpl, template_contexts[ctx_key], dst, create_parent=True, executable=exe, format_python=is_py
        )


cli = typer.Typer(help="Protocol binding generator for MCU Bridge v2.", add_completion=False)


@cli.command()
def main(
    spec_file: Annotated[Path, typer.Option("--spec", help="Protocol specification file (.proto)")],
    bundle_dir: Annotated[Path, typer.Option("--bundle-dir", help="Bazel bundle output directory")],
    pb2_dir: Annotated[Path, typer.Option("--pb2-dir", help="Directory with pre-built raw *_pb2 files")],
    version_file: Annotated[Path | None, typer.Option("--version-file", help="Path to VERSION file")] = None,
) -> None:
    resolved_ver = version_file or VERSION_PATH
    version = resolved_ver.read_text(encoding="utf-8").strip() if resolved_ver.exists() else "0.0.0"
    if version == "0.0.0":
        sys.stderr.write(f"Warning: VERSION file not found at {resolved_ver}, using fallback.\n")
    render_bundle(bundle_dir, pb2_dir, spec_file, version)


if __name__ == "__main__":
    cli()
