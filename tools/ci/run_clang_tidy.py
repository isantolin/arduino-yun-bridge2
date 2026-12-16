#!/usr/bin/env python3
"""Run clang-tidy against project C++ sources in Pigweed Bazel compile databases."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)
DATABASE_ROOT = ROOT / ".compile_commands"
CPP_SUFFIXES = {".cc", ".cpp", ".cxx", ".c++"}
PROJECT_ROOTS = (
    ROOT / "mcubridge-library-arduino" / "src",
    ROOT / "mcubridge-gateway-cpp" / "src",
    ROOT / "third_party" / "avr_pigweed_port",
)


def _source_path(entry: dict[str, Any]) -> Path | None:
    raw_path = entry.get("file")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    source = Path(raw_path)
    if not source.is_absolute():
        directory = entry.get("directory")
        if not isinstance(directory, str) or not directory:
            return None
        source = Path(directory) / source
    try:
        return source.resolve(strict=True)
    except OSError:
        return None


def _is_project_cpp_source(source: Path) -> bool:
    if source.suffix not in CPP_SUFFIXES or not source.is_file():
        return False
    if ".pb." in source.name or source.name.startswith("pb_"):
        return False
    try:
        source.relative_to(ROOT)
    except ValueError:
        # Bazel may expose the AVR port through its external-repository path.
        return "avr_pigweed_port" in source.parts
    return any(source.is_relative_to(root) for root in PROJECT_ROOTS)


def _database_sources(database: Path) -> list[Path]:
    try:
        entries = json.loads(database.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to read compilation database {database}: {exc}") from exc
    if not isinstance(entries, list):
        raise RuntimeError(f"Invalid compilation database format: {database}")
    raw_entries = cast(list[object], entries)
    sources: set[Path] = set()
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        source = _source_path(entry)
        if source is not None and _is_project_cpp_source(source):
            sources.add(source)
    return sorted(sources)


def _nanopb_include_dir() -> Path:
    """Locate the pinned Nanopb headers in Bazel's external repository tree."""
    result = subprocess.run(
        ["bazel", "info", "execution_root"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    execution_root = Path(result.stdout.strip())
    candidates = sorted((execution_root / "external").glob("*/pb.h"))
    if len(candidates) != 1:
        raise RuntimeError(
            "Expected exactly one Bazel external Nanopb pb.h, "
            f"found {len(candidates)} under {execution_root / 'external'}"
        )
    return candidates[0].parent


def _add_nanopb_include(entry: dict[str, Any], include_dir: Path) -> None:
    source = Path(str(entry.get("file", "")))
    if not any(part in {"mcubridge-library-arduino", "avr_pigweed_port"} for part in source.parts):
        return
    arguments = entry.get("arguments")
    if isinstance(arguments, list):
        argument_list = cast(list[str], arguments)
        entry["arguments"] = [*argument_list, "-I", str(include_dir)]
    elif isinstance(entry.get("command"), str):
        command = shlex.split(entry["command"])
        entry["command"] = shlex.join([*command, "-I", str(include_dir)])


def _database_uses_xtensa(entries: object) -> bool:
    if not isinstance(entries, list):
        return False
    for raw_entry in cast(list[object], entries):
        if not isinstance(raw_entry, dict):
            continue
        entry = cast(dict[str, Any], raw_entry)
        arguments = entry.get("arguments")
        command_tokens: list[str] = []
        if isinstance(arguments, list) and arguments:
            command_tokens = [str(item) for item in cast(list[object], arguments)]
        elif isinstance(entry.get("command"), str) and entry["command"]:
            command_tokens = shlex.split(entry["command"])
        if command_tokens and "xtensa" in Path(command_tokens[0]).name.lower():
            return True
    return False


def _clang_supports_xtensa() -> bool:
    clang = shutil.which("clang-21") or shutil.which("clang")
    if clang is None:
        return False
    probe = subprocess.run(
        [clang, "--target=xtensa-esp32s3-elf", "-x", "c++", "-c", "-o", os.devnull, "-"],
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


COMPILE_COMMAND_TARGETS: tuple[str, ...] = (
    "//:gateway_compile_commands",
    "//:arduino_compile_commands",
    "//:avr_compile_commands",
)
XTENSA_CXX = ROOT / ".toolchains" / "xtensa-esp-elf" / "bin" / "xtensa-esp-elf-g++"


def _refresh_compile_databases() -> None:
    targets: list[str] = list(COMPILE_COMMAND_TARGETS)
    if XTENSA_CXX.is_file() and os.access(XTENSA_CXX, os.X_OK):
        targets.append("//:esp32s3_compile_commands")
    for target in targets:
        subprocess.run(["bazel", "run", target, "--", "--verbose"], cwd=ROOT, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skip-refresh",
        action="store_true",
        help="Skip regenerating Bazel compile_commands databases before running clang-tidy",
    )
    args = parser.parse_args(argv)
    if not args.skip_refresh:
        _refresh_compile_databases()
    requested_clang_tidy = os.environ.get("CLANG_TIDY", "clang-tidy-21")
    clang_tidy = (
        str(Path(requested_clang_tidy).resolve())
        if Path(requested_clang_tidy).is_file()
        else shutil.which(requested_clang_tidy) or shutil.which("clang-tidy")
    )
    if clang_tidy is None:
        raise RuntimeError(f"{requested_clang_tidy} (or clang-tidy) not found on PATH")
    databases = sorted(DATABASE_ROOT.rglob("compile_commands.json"))
    if not databases:
        raise RuntimeError(f"No Pigweed Bazel compilation databases found under {DATABASE_ROOT}")

    xtensa_supported = _clang_supports_xtensa()
    analyzed = 0
    nanopb_include_dir = _nanopb_include_dir()
    for database in databases:
        sources = _database_sources(database)
        if not sources:
            continue
        # Bazel's host C++ toolchain is GCC. clang-tidy uses Clang's
        # frontend with the recorded command line, but GCC emits this driver
        # flag which Clang does not recognize. Sanitize only this frontend-
        # incompatible option while preserving every include, define, and
        # language/target flag from the generated Bazel compilation database.
        original_database = database.read_text(encoding="utf-8")
        entries = json.loads(original_database)
        if _database_uses_xtensa(entries) and not xtensa_supported:
            print(
                f"[clang-tidy] Skipping {database.parent.name}: host clang lacks Xtensa target support",
                flush=True,
            )
            continue
        print(
            f"[clang-tidy] {database.parent.name}: {len(sources)} project sources",
            flush=True,
        )
        for entry in entries:
            _add_nanopb_include(entry, nanopb_include_dir)
            arguments = entry.get("arguments")
            if isinstance(arguments, list):
                argument_list = cast(list[str], arguments)
                entry["arguments"] = [
                    argument for argument in argument_list if argument != "-fno-canonical-system-headers"
                ]
            elif isinstance(entry.get("command"), str):
                command = shlex.split(entry["command"])
                command = [argument for argument in command if argument != "-fno-canonical-system-headers"]
                entry["command"] = shlex.join(command)
        try:
            database.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
            subprocess.run(
                [
                    clang_tidy,
                    "-p",
                    str(database.parent),
                    "--quiet",
                    *(str(path) for path in sources),
                ],
                cwd=ROOT,
                check=True,
            )
        finally:
            database.write_text(original_database, encoding="utf-8")
        analyzed += len(sources)

    if analyzed == 0:
        raise RuntimeError("Compilation databases contained no project C++ sources to analyze")
    print(
        f"[clang-tidy] Analyzed {analyzed} source/configuration pairs",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[clang-tidy] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
