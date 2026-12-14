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

from tools import workspace_root

ROOT = workspace_root(__file__)
app = typer.Typer(help="Validate CI JSON artifacts and emit GitHub Step Summary tables.", add_completion=False)


def _append_summary(text: str, summary_file: Path | None) -> None:
    target = summary_file or (Path(p) if (p := os.environ.get("GITHUB_STEP_SUMMARY")) else None)
    if target is None:
        sys.stdout.write(text)
        return
    with target.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _resolve(path: Path) -> Path:
    return path if path.is_absolute() else ROOT / path


@app.command("validate-json")
def validate_json(paths: Annotated[list[Path], typer.Argument(help="JSON files to parse and validate.")]) -> None:
    """Validate that every given file exists, is non-empty, and parses as JSON."""
    for raw_path in paths:
        path = _resolve(raw_path)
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
    if (py_cov := _resolve(python_data)).is_file():
        chunks.append("### 🐍 Python Coverage (coverage.py native)\n")
        cmd = [
            sys.executable,
            "-m",
            "coverage",
            "report",
            f"--data-file={py_cov}",
            "--format=markdown",
            "--fail-under=0",
        ]
        if stdout := subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False).stdout:
            chunks.append(stdout if stdout.endswith("\n") else f"{stdout}\n")

    for title, rel in (
        ("⚡ Arduino MCU C++ Coverage (gcovr)", arduino_summary),
        ("🌐 Gateway C++ Coverage (gcovr)", gateway_summary),
    ):
        if (path := _resolve(rel)).is_file():
            chunks.append(f"\n### {title}\n```\n{path.read_text(encoding='utf-8')}\n```\n")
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
    arduino_dir = _resolve(arduino_logs)
    reports = sorted(arduino_dir.rglob("resource_report.json")) if arduino_dir.is_dir() else []
    lines: list[str] = ["## Firmware resource measurements\n\n"]
    if not reports:
        lines.append("No resource reports were produced by the Arduino build job.\n")
        _append_summary("".join(lines), summary_file)
        return

    lines.append(
        "| Target / build | Flash used | Flash limit | Static RAM used | "
        "Static RAM remaining | ELF Flash | ELF static RAM |\n|---|---:|---:|---:|---:|---:|---:|\n"
    )
    for path in reports:
        r = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
        ef = f"{v} B" if (v := r.get("elf_flash_used_bytes")) is not None else "—"
        er = f"{v} B" if (v := r.get("elf_static_ram_used_bytes")) is not None else "—"
        lines.append(
            f"| {r['target']} / {path.parent.name} | {r['flash_used_bytes']} B | {r['flash_limit_bytes']} B "
            f"| {r['static_ram_used_bytes']} B | {r['static_ram_remaining_bytes']} B | {ef} | {er} |\n"
        )

    stack_dirs = (_resolve(d) for d in (simavr_logs, renode_logs, qemu_logs))
    stack_reports = sorted(
        [p for d in stack_dirs if d.is_dir() for p in d.glob("*_stack_watermark.json")],
        key=lambda p: p.name,
    )
    lines.append("\n### Runtime MCU stack watermark\n\n")
    if stack_reports:
        lines.append("| Target | Stack used | Stack budget | Remaining margin |\n|---|---:|---:|---:|\n")
        for path in stack_reports:
            sr = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
            budget = f"{v} B" if (v := sr.get("stack_budget_bytes")) is not None else "unknown"
            margin = f"{v} B" if (v := sr.get("stack_margin_bytes")) is not None else "unknown"
            lines.append(f"| {sr['target']} | {sr['stack_used_bytes']} B | {budget} | {margin} |\n")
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
    py_entries = [str(ROOT), str(ROOT / "mcubridge"), str(ROOT / "mcubridge-client-examples")]
    if existing := env.get("PYTHONPATH"):
        py_entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(py_entries)

    res = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", f"import {module}"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        sys.stderr.write(res.stdout)
        raise typer.Exit(code=res.returncode)
    captured = res.stdout.splitlines()
    tail = "\n".join(captured[-tail_lines:] if tail_lines > 0 else captured)
    _append_summary(f"### ⏱️ Python Import Time Profile\n```\n{tail}\n```\n", summary_file)


if __name__ == "__main__":
    app()
