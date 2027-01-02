"""Codebase Auditor for SIL-2 / MIL-SPEC Integrity.

Enforces Rule 3, Rule 4, Rule 8, and Rule 27 compliance across the codebase
using Semgrep declarative analysis and Protobuf schema integrity.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
from collections import deque
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import cast

import typer
from google.protobuf.descriptor import Descriptor, EnumDescriptor, FieldDescriptor, FileDescriptor

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parent.parent.parent
)
if str(ROOT / "mcubridge") not in sys.path:
    sys.path.insert(0, str(ROOT / "mcubridge"))
SEMGREP_MAX_SKIPPED_LINES = 3

_IGNORED_SOURCE_DIRS = {
    ".git",
    ".toolchains",
    ".tox",
    ".tmp_tests",
    ".venv",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "openwrt-sdk",
    "__pycache__",
    "typings",
    "third_party",
}
_PROTO_USAGE_SUFFIXES = {".py", ".pyi", ".h", ".hpp", ".cpp", ".cc", ".c", ".ino", ".js", ".uc", ".sh", ".j2"}
_PROTO_GENERATED_NAMES = {
    "config_schema.json",
    "defaults.sh",
    "config_schema.pb.c",
    "config_schema.pb.h",
    "mcu_wire.pb.c",
    "mcu_wire.pb.h",
    "mcu_wire.rpc.pb.h",
    "rpc_hw_config.h",
    "rpc_protocol.h",
}
_PROTO_GENERATED_SUFFIXES = (
    "_pb2.py",
    "_pb2.pyi",
    "_grpc.py",
    ".pwpb.h",
    ".raw_rpc.pb.h",
    ".rpc.pb.h",
    ".pb.h",
    ".pb.c",
)
_PROD_PROTO_REL_ROOTS: tuple[tuple[str, ...], ...] = (
    ("mcubridge", "mcubridge"),
    ("mcubridge", "scripts"),
    ("mcubridge-client-examples", "mcubridge_client"),
    ("mcubridge-client-examples", "examples"),
    ("mcubridge-library-arduino",),
    ("mcubridge-gateway-cpp",),
    ("luci-app-mcubridge",),
    ("tools", "protocol"),
)
_ALL_PROTO_REL_ROOTS: tuple[tuple[str, ...], ...] = (
    *_PROD_PROTO_REL_ROOTS,
    ("mcubridge", "tests"),
    ("mcubridge-client-examples", "tests"),
    ("tools",),
)


def run_command(
    command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str] | OSError:
    try:
        return subprocess.run(command, cwd=cwd or ROOT, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        return exc


def _buf_check(buf_bin: str, label: str, cwd: Path, *arguments: str) -> str | None:
    result = run_command([buf_bin, *arguments], cwd=cwd)
    if isinstance(result, OSError):
        return f"{label} Execution Error: {result}"
    if result.returncode == 0:
        return None
    return f"{label}:\n{result.stdout.strip() or result.stderr.strip() or 'command failed without output'}"


def _semgrep_error_type(error: dict[str, object]) -> str:
    raw_type = error.get("type")
    if isinstance(raw_type, list):
        parts = cast(list[object], raw_type)
        return str(parts[0]) if parts else "unknown"
    return str(raw_type) if raw_type else "unknown"


def _semgrep_coverage_findings(raw_errors: object) -> list[str]:
    """Turn Semgrep errors into findings so unanalysed code never passes silently."""
    if not isinstance(raw_errors, list):
        return []
    findings: list[str] = []
    for raw_error in cast(list[object], raw_errors):
        if not isinstance(raw_error, dict):
            continue
        error = cast(dict[str, object], raw_error)
        error_type, path_str = _semgrep_error_type(error), str(error.get("path") or "")
        if error_type != "PartialParsing":
            lines = str(error.get("message") or "").strip().splitlines()
            findings.append(
                f"Semgrep Coverage Error [{error_type}]: {path_str} - {lines[0] if lines else 'no message'}"
            )
            continue
        raw_spans = error.get("spans")
        for raw_span in cast(list[object], raw_spans) if isinstance(raw_spans, list) else ():
            if not isinstance(raw_span, dict):
                continue
            span = cast(dict[str, dict[str, int]], raw_span)
            start = span.get("start", {}).get("line", 0)
            end = span.get("end", {}).get("line", start)
            if end - start + 1 > SEMGREP_MAX_SKIPPED_LINES:
                findings.append(
                    f"Semgrep Coverage Error [PartialParsing]: {path_str}:{start}-{end} - "
                    f"{end - start + 1} lines unparsed (max {SEMGREP_MAX_SKIPPED_LINES})"
                )
    return findings


def audit_semgrep() -> list[str]:
    """Audit Python and C++ source files using declarative Semgrep rules."""
    semgrep_bin = shutil.which("semgrep")
    if not semgrep_bin:
        local_bin = Path.home() / ".local" / "bin" / "semgrep"
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            semgrep_bin = str(local_bin)
    if not semgrep_bin:
        return ["Semgrep Executable Missing: 'semgrep' binary not found in PATH"]

    env = os.environ.copy()
    env.setdefault("SEMGREP_CORE_EXTRA", "-use_parmap")
    res = run_command([semgrep_bin, "--config", str(ROOT / ".semgrep.yml"), "--json"], env=env)
    if isinstance(res, OSError):
        return [f"Semgrep Execution Error: {res}"]
    if res.returncode != 0:
        return [f"Semgrep Execution Error: {res.stderr.strip() or 'exit code ' + str(res.returncode)}"]
    if not res.stdout or not res.stdout.strip():
        return ["Semgrep Execution Error: Empty output received from Semgrep"]
    try:
        raw_data: object = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        return [f"Semgrep JSON Parse Error: {exc}"]
    if not isinstance(raw_data, dict):
        return ["Semgrep JSON Parse Error: results must be a list"]

    data = cast(dict[str, object], raw_data)
    if not isinstance(data.get("results"), list):
        return ["Semgrep JSON Parse Error: results must be a list"]
    findings: list[str] = []
    for raw_r in cast(list[object], data["results"]):
        if not isinstance(raw_r, dict):
            continue
        r = cast(dict[str, object], raw_r)
        start_obj, extra_obj = r.get("start"), r.get("extra")
        line_val = cast(dict[str, object], start_obj).get("line") if isinstance(start_obj, dict) else 0
        line = line_val if isinstance(line_val, int) else 0
        msg = str(cast(dict[str, object], extra_obj).get("message") or "") if isinstance(extra_obj, dict) else ""
        findings.append(f"Semgrep Violation [{r.get('check_id') or 'rule'}]: {r.get('path') or ''}:{line} - {msg}")
    return findings + _semgrep_coverage_findings(data.get("errors"))


def audit_proto_integrity(proto_path: Path | None = None) -> list[str]:
    """Audit Protobuf definitions with Buf (lint and breaking change checks) [SIL-2]."""
    print("Auditing Protobuf definitions...")
    target = proto_path or (ROOT / "tools" / "protocol" / "cloud_gateway.proto")
    if not target.exists():
        return [f"Protobuf spec missing: {target}"]
    configured_buf = os.environ.get("BUF_BIN")
    buf_bin = (
        str(Path(configured_buf).resolve())
        if configured_buf and Path(configured_buf).is_file()
        else shutil.which("buf")
    )
    if not buf_bin:
        return ["Buf Executable Missing: 'buf' binary not found in PATH"]

    module_dir = target.parent
    checks: list[tuple[str, Path, tuple[str, ...]]] = [
        ("Buf Lint Violation", module_dir, ("lint",)),
        ("Buf Build Failure", module_dir, ("build",)),
        ("Buf Format Violation", ROOT, ("format", "-d", str(module_dir), "--exit-code")),
    ]
    if (ROOT / ".git").exists() and target == (ROOT / "tools" / "protocol" / "cloud_gateway.proto"):
        checks.append(
            (
                "Buf Breaking Change Violation",
                ROOT,
                ("breaking", str(module_dir), "--against", ".git#subdir=tools/protocol"),
            )
        )
    return [f for label, cwd, args in checks if (f := _buf_check(buf_bin, label, cwd, *args))]


def _is_scannable_proto_source(path: Path, *, root: Path | None = None, include_tests: bool = False) -> bool:
    if not path.is_file() or path.suffix not in _PROTO_USAGE_SUFFIXES:
        return False
    try:
        rel = path.relative_to(root or ROOT)
    except ValueError:
        rel = path
    if _IGNORED_SOURCE_DIRS.intersection(rel.parts) or path.name in _PROTO_GENERATED_NAMES:
        return False
    if not include_tests and ("tests" in rel.parts[:-1] or rel.parts[:2] == ("tools", "audit")):
        return False
    return not path.name.endswith(_PROTO_GENERATED_SUFFIXES) and not (
        path.name == "protocol.py" and path.parent.name in {"protocol", "mcubridge_client"}
    )


def _extract_file_identifiers(path: Path) -> set[str]:
    content = path.read_text(encoding="utf-8")
    if path.suffix in {".py", ".pyi"}:
        return {
            tok.string for tok in tokenize.generate_tokens(io.StringIO(content).readline) if tok.type == tokenize.NAME
        }
    return set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", re.sub(r"/\*.*?\*/|//[^\n]*", " ", content, flags=re.DOTALL)))


def _collect_proto_identifiers(*, root: Path | None = None, include_tests: bool = False) -> set[str]:
    base_root = root or ROOT
    identifiers: set[str] = set()
    seen: set[Path] = set()
    for rel_parts in _ALL_PROTO_REL_ROOTS if include_tests else _PROD_PROTO_REL_ROOTS:
        source_root = base_root.joinpath(*rel_parts)
        if not source_root.exists():
            continue
        for path in source_root.rglob("*"):
            if path not in seen and _is_scannable_proto_source(path, root=base_root, include_tests=include_tests):
                seen.add(path)
                identifiers.update(_extract_file_identifiers(path))
    return identifiers


def _collect_identifier_suffixes(root: Path | None = None) -> set[str]:
    identifiers = _collect_proto_identifiers(root=root, include_tests=True)
    suffixes = identifiers.copy()
    for token in identifiers:
        cur = token
        while "_" in cur:
            cur = cur.partition("_")[2]
            suffixes.add(cur)
    return suffixes


def collect_production_proto_identifiers(root: Path | None = None) -> set[str]:
    """Collect identifiers from production, C++, LuCI, and codegen sources (excluding tests and generated files)."""
    identifiers = _collect_proto_identifiers(root=root, include_tests=False)
    return identifiers | {token.removeprefix("rpc_pb_") for token in identifiers}


def _is_map_entry_message(message_desc: Descriptor) -> bool:
    return message_desc.GetOptions().map_entry


def _iter_descriptor_messages(descriptor: FileDescriptor) -> Iterator[Descriptor]:
    stack: list[Descriptor] = list(descriptor.message_types_by_name.values())
    while stack:
        msg = stack.pop()
        if not _is_map_entry_message(msg):
            yield msg
            stack.extend(msg.nested_types)


def _iter_descriptor_enums(descriptor: FileDescriptor) -> Iterator[EnumDescriptor]:
    yield from descriptor.enum_types_by_name.values()
    for msg in _iter_descriptor_messages(descriptor):
        yield from msg.enum_types


def _collect_extension_type_names(descriptors: Sequence[FileDescriptor]) -> set[str]:
    """Collect full names of message/enum types used exclusively as google.protobuf.*Options extensions."""
    ext_types: set[str] = set()
    pending: deque[Descriptor] = deque()
    for desc in descriptors:
        for ext in desc.extensions_by_name.values():
            if ext.message_type is not None:
                pending.append(ext.message_type)
            if ext.enum_type is not None:
                ext_types.add(ext.enum_type.full_name)
    while pending:
        msg = pending.popleft()
        if msg.full_name in ext_types:
            continue
        ext_types.add(msg.full_name)
        for field in msg.fields:
            if field.message_type is not None and field.message_type.full_name not in ext_types:
                pending.append(field.message_type)
            if field.enum_type is not None:
                ext_types.add(field.enum_type.full_name)
    return ext_types


def _relative_proto_name(descriptor: FileDescriptor, full_name: str) -> str:
    prefix = f"{descriptor.package}."
    return full_name.removeprefix(prefix) if descriptor.package and full_name.startswith(prefix) else full_name


def audit_proto_descriptors_reachability(
    descriptors: Sequence[FileDescriptor], prod_identifiers: set[str]
) -> list[str]:
    """Verify every non-extension message and enum is reachable from production/codegen callers."""
    ext_names = _collect_extension_type_names(descriptors)
    tokens = prod_identifiers | {tok.removeprefix("rpc_pb_") for tok in prod_identifiers}

    msgs = {
        m.full_name: (fd, m)
        for fd in descriptors
        for m in _iter_descriptor_messages(fd)
        if m.full_name not in ext_names
    }
    enums = {
        e.full_name: (fd, e) for fd in descriptors for e in _iter_descriptor_enums(fd) if e.full_name not in ext_names
    }
    reachable: set[str] = set()
    queue: deque[Descriptor] = deque()

    def _mark_field(field: FieldDescriptor) -> None:
        if (
            field.message_type is not None
            and field.message_type.full_name in msgs
            and field.message_type.full_name not in reachable
        ):
            reachable.add(field.message_type.full_name)
            queue.append(field.message_type)
        if field.enum_type is not None and field.enum_type.full_name in enums:
            reachable.add(field.enum_type.full_name)

    for full_name, (_, msg) in msgs.items():
        if msg.name in tokens:
            reachable.add(full_name)
            queue.append(msg)
    for full_name, (_, enum_desc) in enums.items():
        if enum_desc.name in tokens or any(
            not v.name.endswith("_UNSPECIFIED") and (v.name in tokens or f"{enum_desc.name}_{v.name}" in tokens)
            for v in enum_desc.values
        ):
            reachable.add(full_name)

    while queue:
        for field in queue.popleft().fields:
            if field.message_type is not None and _is_map_entry_message(field.message_type):
                if (val_field := field.message_type.fields_by_name.get("value")) is not None:
                    _mark_field(val_field)
            else:
                _mark_field(field)

    findings: list[str] = []
    for fd in descriptors:
        findings.extend(
            f"Unused Protobuf message: {fd.name}:{name}"
            for name in sorted(
                _relative_proto_name(fd, m.full_name)
                for m in _iter_descriptor_messages(fd)
                if m.full_name in msgs and m.full_name not in reachable
            )
        )
        findings.extend(
            f"Unused Protobuf enum: {fd.name}:{name}"
            for name in sorted(
                _relative_proto_name(fd, e.full_name)
                for e in _iter_descriptor_enums(fd)
                if e.full_name in enums and e.full_name not in reachable
            )
        )
    return findings


def audit_proto_usage(root: Path | None = None) -> list[str]:
    """Find unused constants, enum values, and unreachable Protobuf messages/enums across all schemas."""
    from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2 as pb, mcu_wire_pb2
    from mcubridge.protocol.gateway import gateway_control_pb2

    suffixes = _collect_identifier_suffixes(root)
    constants = pb.DESCRIPTOR.GetOptions().Extensions[pb.constants]
    cfg_refs = {
        f.GetOptions().Extensions[pb.config_default_ref].partition(".")[2]
        for f in pb.RuntimeConfig.DESCRIPTOR.fields
        if f.GetOptions().HasExtension(pb.config_default_ref)
        and f.GetOptions().Extensions[pb.config_default_ref].startswith("constants.")
    }
    findings = [
        f"Unused Protobuf constant: Constants.{f.name}={getattr(constants, f.name)}"
        for f in pb.Constants.DESCRIPTOR.fields
        if f.name not in cfg_refs
        and not any(
            name and name in suffixes
            for name in (f.name, f.GetOptions().Extensions[pb.py_name], f.GetOptions().Extensions[pb.cpp_name])
        )
    ]
    for enum_desc in pb.DESCRIPTOR.enum_types_by_name.values():
        findings.extend(
            f"Unused Protobuf enum value: {enum_desc.name}.{v.name}"
            for v in enum_desc.values
            if not v.name.endswith("_UNSPECIFIED") and v.name not in suffixes
        )
    descriptors = (pb.DESCRIPTOR, mcu_wire_pb2.DESCRIPTOR, cloud_gateway_pb2.DESCRIPTOR, gateway_control_pb2.DESCRIPTOR)
    return findings + audit_proto_descriptors_reachability(descriptors, collect_production_proto_identifiers(root))


app = typer.Typer(description="Audit codebase for SIL-2/MIL-SPEC violations and shims.", add_completion=False)


@app.command()
def main() -> None:
    """Execute Semgrep and protobuf compliance audits."""
    all_findings = audit_semgrep() + audit_proto_integrity() + audit_proto_usage()
    print("\n--- RESULTS ---")
    if not all_findings:
        print("No violations or shims found! The codebase is 100% clean and compliant.")
        return
    for f in all_findings:
        print(f"  [VIOLATION] {f}")
    raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
