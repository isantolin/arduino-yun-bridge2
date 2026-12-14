#!/usr/bin/env python3
"""Bazel-invoked CI summary, JSON validation, coverage, and import-time profiler."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Annotated, cast

import typer

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)

app = typer.Typer(
    help="Validate CI JSON artifacts and emit GitHub Step Summary tables.",
    add_completion=False,
)


def _summary_target(summary_file: Path | None) -> Path | None:
    """Resolve the Markdown summary destination path."""
    if summary_file is not None:
        return summary_file
    env_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    return Path(env_summary) if env_summary else None


def _append_summary(text: str, summary_file: Path | None) -> None:
    """Append Markdown text to GITHUB_STEP_SUMMARY or stdout."""
    target = _summary_target(summary_file)
    if target is None:
        sys.stdout.write(text)
        return
    with target.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _resolve_workspace_path(path: Path) -> Path:
    """Resolve relative paths against the Bazel workspace root."""
    return path if path.is_absolute() else ROOT / path


@app.command("validate-json")
def validate_json(
    paths: Annotated[list[Path], typer.Argument(help="JSON files to parse and validate.")],
) -> None:
    """Validate that every given file exists, is non-empty, and parses as JSON."""
    for raw_path in paths:
        path = _resolve_workspace_path(raw_path)
        if not path.is_file() or path.stat().st_size == 0:
            print(f"::error::Missing or empty JSON file: {raw_path}", file=sys.stderr)
            raise typer.Exit(code=1)
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"::error::Invalid JSON in {raw_path}: {exc}", file=sys.stderr)
            raise typer.Exit(code=1) from exc
    print(f"✅ Validated {len(paths)} JSON file(s)")


@app.command("coverage-summary")
def coverage_summary(
    python_data: Annotated[Path, typer.Option("--python-data")] = Path("coverage/python/.coverage"),
    arduino_summary: Annotated[Path, typer.Option("--arduino-summary")] = Path("coverage/arduino/summary.txt"),
    gateway_summary: Annotated[Path, typer.Option("--gateway-summary")] = Path("coverage/gateway/summary.txt"),
    summary_file: Annotated[Path | None, typer.Option("--summary-file")] = None,
) -> None:
    """Emit combined Python (coverage.py) and C++ (gcovr) coverage summary."""
    chunks: list[str] = ["## 📊 Test & Coverage Summary\n"]

    py_cov_path = _resolve_workspace_path(python_data)
    if py_cov_path.is_file():
        chunks.append("### 🐍 Python Coverage (coverage.py native)\n")
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "report",
                f"--data-file={py_cov_path}",
                "--format=markdown",
                "--fail-under=0",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout:
            chunks.append(result.stdout)
            if not result.stdout.endswith("\n"):
                chunks.append("\n")

    ard_path = _resolve_workspace_path(arduino_summary)
    if ard_path.is_file():
        chunks.append("\n### ⚡ Arduino MCU C++ Coverage (gcovr)\n```\n")
        chunks.append(ard_path.read_text(encoding="utf-8"))
        chunks.append("\n```\n")

    gw_path = _resolve_workspace_path(gateway_summary)
    if gw_path.is_file():
        chunks.append("\n### 🌐 Gateway C++ Coverage (gcovr)\n```\n")
        chunks.append(gw_path.read_text(encoding="utf-8"))
        chunks.append("\n```\n")

    _append_summary("".join(chunks), summary_file)


@app.command("firmware-summary")
def firmware_summary(
    arduino_logs: Annotated[Path, typer.Option("--arduino-logs")] = Path("arduino-logs"),
    simavr_logs: Annotated[Path, typer.Option("--simavr-logs")] = Path("simavr-logs"),
    renode_logs: Annotated[Path, typer.Option("--renode-logs")] = Path("renode-logs"),
    qemu_logs: Annotated[Path, typer.Option("--qemu-logs")] = Path("qemu-logs"),
    summary_file: Annotated[Path | None, typer.Option("--summary-file")] = None,
) -> None:
    """Emit firmware Flash/SRAM resource measurements and MCU stack watermarks."""
    arduino_dir = _resolve_workspace_path(arduino_logs)
    reports = sorted(arduino_dir.rglob("resource_report.json")) if arduino_dir.is_dir() else []

    lines: list[str] = ["## Firmware resource measurements\n\n"]
    if not reports:
        lines.append("No resource reports were produced by the Arduino build job.\n")
    else:
        lines.append(
            "| Target / build | Flash used | Flash limit | Static RAM used | "
            "Static RAM remaining | ELF Flash | ELF static RAM |\n"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|\n")
        for path in reports:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
            report = cast(dict[str, object], raw)
            elf_flash = report.get("elf_flash_used_bytes")
            elf_ram = report.get("elf_static_ram_used_bytes")
            elf_flash_str = f"{elf_flash} B" if elf_flash is not None else "—"
            elf_ram_str = f"{elf_ram} B" if elf_ram is not None else "—"
            lines.append(
                f"| {report['target']} / {path.parent.name} "
                f"| {report['flash_used_bytes']} B "
                f"| {report['flash_limit_bytes']} B "
                f"| {report['static_ram_used_bytes']} B "
                f"| {report['static_ram_remaining_bytes']} B "
                f"| {elf_flash_str} "
                f"| {elf_ram_str} |\n"
            )

        stack_dirs = (
            _resolve_workspace_path(simavr_logs),
            _resolve_workspace_path(renode_logs),
            _resolve_workspace_path(qemu_logs),
        )
        stack_reports = sorted(
            [p for d in stack_dirs if d.is_dir() for p in d.glob("*_stack_watermark.json")],
            key=lambda p: p.name,
        )
        lines.append("\n### Runtime MCU stack watermark\n\n")
        if stack_reports:
            lines.append("| Target | Stack used | Stack budget | Remaining margin |\n")
            lines.append("|---|---:|---:|---:|\n")
            for path in stack_reports:
                raw_stack: object = json.loads(path.read_text(encoding="utf-8"))
                stack_report = cast(dict[str, object], raw_stack)
                budget = stack_report.get("stack_budget_bytes")
                margin = stack_report.get("stack_margin_bytes")
                budget_str = f"{budget} B" if budget is not None else "unknown"
                margin_str = f"{margin} B" if margin is not None else "unknown"
                lines.append(
                    f"| {stack_report['target']} "
                    f"| {stack_report['stack_used_bytes']} B "
                    f"| {budget_str} "
                    f"| {margin_str} |\n"
                )
        else:
            lines.append("No MCU stack watermark report was produced for this run.\n")

    _append_summary("".join(lines), summary_file)


@app.command("import-profile")
def import_profile(
    module: Annotated[str, typer.Option("--module")] = "mcubridge",
    tail_lines: Annotated[int, typer.Option("--tail")] = 25,
    summary_file: Annotated[Path | None, typer.Option("--summary-file")] = None,
) -> None:
    """Measure Python module import time using the hermetic Bazel interpreter."""
    env = os.environ.copy()
    pythonpath_entries = [str(ROOT), str(ROOT / "mcubridge"), str(ROOT / "mcubridge-client-examples")]
    existing = env.get("PYTHONPATH")
    if existing:
        pythonpath_entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)

    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", f"import {module}"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        raise typer.Exit(code=result.returncode)

    captured = result.stdout.splitlines()
    tail = "\n".join(captured[-tail_lines:]) if tail_lines > 0 else "\n".join(captured)
    _append_summary(f"### ⏱️ Python Import Time Profile\n```\n{tail}\n```\n", summary_file)


if __name__ == "__main__":
    app()
