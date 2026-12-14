#!/usr/bin/env python3
"""Export resource, tokenizer, and stack reports from the canonical Bazel AVR ELF.

The production BridgeControl firmware is built only by Bazel. Arduino CLI remains
available for compiling independent library examples and API integration sketches.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from elftools.elf.elffile import ELFFile

from tools.boards import BOARD_MEGA
from tools.ci.bazel_firmware import AVR_EXAMPLE_TARGETS, extract_token_database, query_target_files
from tools.ci.firmware_resource_report import DEFAULT_STACK_FIELDS, parse_stack_usage

TARGET = AVR_EXAMPLE_TARGETS["BridgeControl"]


def run(command: list[str], *, cwd: Path) -> str:
    """Run a command and return stdout, preserving useful failure output."""
    result = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def find_firmware_elf(workspace: Path, target: str = TARGET) -> Path:
    """Resolve the ELF emitted by the actual Bazel target, not a guessed path."""
    candidates = [p for p in query_target_files(workspace, "--config=avr", target) if p.suffix == ".elf"]
    if len(candidates) != 1:
        raise RuntimeError(
            f"Expected exactly one ELF from {target}, found {len(candidates)}: {', '.join(map(str, candidates))}"
        )
    return candidates[0]


def measure_elf(elf_path: Path, stack_usage_dir: Path | None = None, *, target: str = TARGET) -> dict[str, Any]:
    """Measure Flash and SRAM from the linked ELF, without Arduino CLI summaries."""
    with elf_path.open("rb") as stream:
        sections: dict[str, int] = {
            str(s.name): int(s["sh_size"])
            for s in ELFFile(stream).iter_sections()
            if s.name in {".text", ".data", ".bss", ".noinit"}
        }
    if missing := {".text", ".data", ".bss"} - sections.keys():
        raise ValueError(f"ELF is missing required AVR sections: {', '.join(sorted(missing))}")

    flash = sections[".text"] + sections[".data"]
    ram = sections[".data"] + sections[".bss"] + sections.get(".noinit", 0)
    report: dict[str, Any] = {
        "schema_version": 1,
        "target": target,
        "board": BOARD_MEGA.label,
        "measurement_source": "Bazel-linked ELF sections (pyelftools)",
        "flash_used_bytes": flash,
        "flash_limit_bytes": BOARD_MEGA.max_flash,
        "flash_remaining_bytes": BOARD_MEGA.max_flash - flash,
        "static_ram_used_bytes": ram,
        "static_ram_remaining_bytes": BOARD_MEGA.max_ram - ram,
        "static_ram_limit_bytes": BOARD_MEGA.max_ram,
        "elf_flash_used_bytes": flash,
        "elf_static_ram_used_bytes": ram,
        "elf_text_bytes": sections[".text"],
        "elf_data_bytes": sections[".data"],
        "elf_bss_bytes": sections[".bss"],
        "elf_noinit_bytes": sections.get(".noinit", 0),
        **DEFAULT_STACK_FIELDS,
    }
    if stack_usage_dir is not None:
        report.update(parse_stack_usage(stack_usage_dir))
    if flash > BOARD_MEGA.max_flash:
        raise ValueError(f"Firmware Flash usage {flash} exceeds {BOARD_MEGA.max_flash} bytes")
    if ram > BOARD_MEGA.max_ram:
        raise ValueError(f"Firmware static RAM usage {ram} exceeds {BOARD_MEGA.max_ram} bytes")
    return report


def export_target_report(workspace: Path, target: str, output_dir: Path, *, skip_build: bool = False) -> dict[str, Any]:
    """Export ELF, resource report, .su stack records, and tokens.csv for one AVR target."""
    output_dir.mkdir(parents=True, exist_ok=True)
    if not skip_build:
        print(f"Building {target} with Bazel...", flush=True)
        run(["bazel", "build", "--config=avr", target], cwd=workspace)

    exported_elf = output_dir / "firmware.elf"
    shutil.copy2(find_firmware_elf(workspace, target), exported_elf)
    if hex_files := [p for p in query_target_files(workspace, "--config=avr", target) if p.suffix == ".hex"]:
        shutil.copy2(hex_files[0], output_dir / "firmware.hex")

    stack_root = Path(run(["bazel", "info", "execution_root"], cwd=workspace).strip()) / "bazel-out"
    stack_records = sorted(stack_root.rglob("*.su")) if stack_root.is_dir() else []
    exported_stack_dir = output_dir / "stack_usage"
    for record in stack_records:
        dst = exported_stack_dir / record.relative_to(stack_root)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(record, dst)

    report = measure_elf(exported_elf, exported_stack_dir if stack_records else None, target=target)
    if not stack_records:
        report["stack_usage_scope"] = (
            "GCC .su side outputs were not exposed by this Bazel compile action; runtime stack peak is not measured"
        )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    (output_dir / "resource_report.json").write_text(rendered + "\n", encoding="utf-8")
    token_csv = extract_token_database(exported_elf, output_dir / "tokens.csv", cwd=workspace)
    print(
        f"ELF: {exported_elf}\nResource report: {output_dir / 'resource_report.json'}\n"
        f"Tokenizer database: {token_csv}\n{rendered}"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("arduino-logs/bazel/arduino-avr-mega/BridgeControl"))
    parser.add_argument(
        "--examples-dir",
        type=Path,
        default=Path("arduino-logs/bazel/arduino-avr-mega"),
        help="Root directory used when --examples is specified.",
    )
    parser.add_argument("--target", default=TARGET)
    parser.add_argument("--examples", action="store_true", help="Export reports for all AVR examples.")
    parser.add_argument("--skip-build", action="store_true")
    args = parser.parse_args()

    workspace = Path(os.environ.get("BUILD_WORKSPACE_DIRECTORY") or Path.cwd()).resolve()
    if args.examples:
        if not args.skip_build:
            print("Building //mcubridge-library-arduino:avr_examples with Bazel...", flush=True)
            run(["bazel", "build", "--config=avr", "//mcubridge-library-arduino:avr_examples"], cwd=workspace)
        examples_root = args.examples_dir if args.examples_dir.is_absolute() else workspace / args.examples_dir
        for sketch_name, target in AVR_EXAMPLE_TARGETS.items():
            export_target_report(workspace, target, examples_root / sketch_name, skip_build=True)
        return 0
    output_dir = args.output_dir if args.output_dir.is_absolute() else workspace / args.output_dir
    export_target_report(workspace, args.target, output_dir, skip_build=args.skip_build)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
