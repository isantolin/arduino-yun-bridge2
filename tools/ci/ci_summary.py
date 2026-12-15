#!/usr/bin/env python3
"""Bazel-invoked CI summary, JSON validation, coverage, and import-time profiler."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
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


def _format_lcov_summary(lcov_path: Path) -> str:
    """Format a compact text table from a Bazel LCOV report."""
    records: list[tuple[str, int, int, int, int]] = []
    cur_file = ""
    lf = lh = brf = brh = 0
    for raw in lcov_path.read_text(encoding="utf-8").splitlines():
        if raw.startswith("SF:"):
            cur_file = raw[3:]
            lf = lh = brf = brh = 0
        elif raw.startswith("LF:"):
            lf = int(raw[3:] or 0)
        elif raw.startswith("LH:"):
            lh = int(raw[3:] or 0)
        elif raw.startswith("BRF:"):
            brf = int(raw[4:] or 0)
        elif raw.startswith("BRH:"):
            brh = int(raw[4:] or 0)
        elif raw == "end_of_record" and cur_file:
            records.append((cur_file, lh, lf, brh, brf))
    if not records:
        return ""
    tot_lh = sum(r[1] for r in records)
    tot_lf = sum(r[2] for r in records)
    tot_brh = sum(r[3] for r in records)
    tot_brf = sum(r[4] for r in records)
    lines = [
        "| File | Lines | Branches |",
        "| :--- | ---: | ---: |",
    ]
    for sf, r_lh, r_lf, r_brh, r_brf in records:
        lp = f"{(100.0 * r_lh / r_lf):.1f}%" if r_lf else "-"
        bp = f"{(100.0 * r_brh / r_brf):.1f}%" if r_brf else "-"
        lines.append(f"| `{sf}` | {r_lh}/{r_lf} ({lp}) | {r_brh}/{r_brf} ({bp}) |")
    tlp = f"{(100.0 * tot_lh / tot_lf):.1f}%" if tot_lf else "-"
    tbp = f"{(100.0 * tot_brh / tot_brf):.1f}%" if tot_brf else "-"
    lines.append(f"| **TOTAL** | **{tot_lh}/{tot_lf} ({tlp})** | **{tot_brh}/{tot_brf} ({tbp})** |")
    return "\n".join(lines)


@app.command("coverage-summary")
def coverage_summary(
    python_data: Annotated[Path, typer.Option("--python-data")] = Path("coverage/python/.coverage"),
    arduino_summary: Annotated[Path, typer.Option("--arduino-summary")] = Path("coverage/arduino/summary.txt"),
    gateway_summary: Annotated[Path, typer.Option("--gateway-summary")] = Path("coverage/gateway/summary.txt"),
    gateway_lcov: Annotated[Path, typer.Option("--gateway-lcov")] = Path("coverage/gateway/coverage.lcov"),
    summary_file: Annotated[Path | None, typer.Option("--summary-file")] = None,
) -> None:
    """Emit combined Python (coverage.py) and C++ coverage summary."""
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

    if (ard_path := _resolve(arduino_summary)).is_file():
        ard_txt = ard_path.read_text(encoding="utf-8")
        ard_rows: list[str] = []
        pat = re.compile(
            r"^(Line|Branch|Function)\s+coverage:\s+([0-9.]+%)\s+\(([^)]+)\),\s+required\s+(.+)$"
        )
        for raw_line in ard_txt.splitlines():
            if m := pat.match(raw_line.strip()):
                ard_rows.append(f"| {m.group(1)} | {m.group(2)} | {m.group(3)} | {m.group(4)} |")
        if ard_rows:
            ard_hdr = ["| Metric | Coverage | Covered / Total | Required |", "| :--- | ---: | ---: | ---: |"]
            ard_table = "\n".join([*ard_hdr, *ard_rows])
            chunks.append(f"\n### ⚡ Arduino MCU C++ Coverage (Bazel LCOV)\n\n{ard_table}\n")
        else:
            chunks.append(f"\n### ⚡ Arduino MCU C++ Coverage (Bazel LCOV)\n```\n{ard_txt}\n```\n")
    if (gw_lcov := _resolve(gateway_lcov)).is_file() and (lcov_txt := _format_lcov_summary(gw_lcov)):
        chunks.append(f"\n### 🌐 Gateway C++ Coverage (Bazel LCOV)\n\n{lcov_txt}\n")
    elif (gw_path := _resolve(gateway_summary)).is_file():
        chunks.append(f"\n### 🌐 Gateway C++ Coverage (gcovr)\n```\n{gw_path.read_text(encoding='utf-8')}\n```\n")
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
            budget = f"{v} B" if (v := sr.get("stack_budget_bytes")) is not None else "—"
            margin = f"{v} B" if (v := sr.get("stack_margin_bytes")) is not None else "—"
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
    import_rows: list[str] = []
    for raw_line in captured:
        if not raw_line.startswith("import time:"):
            continue
        parts = raw_line[len("import time:") :].split("|", 2)
        if len(parts) != 3:
            continue
        self_us, cum_us, pkg = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if self_us.isdigit():
            import_rows.append(f"| {self_us} | {cum_us} | `{pkg}` |")
    if import_rows:
        selected = import_rows[-tail_lines:] if tail_lines > 0 else import_rows
        table = "\n".join(["| Self (us) | Cumulative (us) | Package |", "| ---: | ---: | :--- |", *selected])
        _append_summary(f"### ⏱️ Python Import Time Profile\n\n{table}\n", summary_file)
    else:
        tail = "\n".join(captured[-tail_lines:] if tail_lines > 0 else captured)
        _append_summary(f"### ⏱️ Python Import Time Profile\n```\n{tail}\n```\n", summary_file)


if __name__ == "__main__":
    app()
