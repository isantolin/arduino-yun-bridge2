#!/usr/bin/env python3
"""Consolidate multi-architecture hardware emulation summaries into a single unified matrix. [SIL-2 / Rule 37]"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(
    description="Consolidate simavr and Renode hardware emulation summaries into a single matrix.",
    add_completion=False,
)

_MD_ROW_PATTERN = re.compile(
    r"^\|\s*\*\*(?P<name>[^*]+)\*\*(?:<br>`(?P<fqbn>[^`]+)`)?\s*\|"
    r"\s*(?P<arch>[^|]+)\|\s*(?P<comp>[^|]+)\|\s*(?P<emu>[^|]+)\|"
    r"\s*\*\*(?P<res>[^*]+)\*\*\s*\|"
)


def _load_engine_boards(
    summary_dir: Path, json_filename: str, md_filename: str, default_engine: str, default_arch: str
) -> list[dict[str, str]]:
    """Load board results from JSON if present, falling back to parsing markdown table rows."""
    if (json_path := summary_dir / json_filename).exists():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
            engine = data.get("engine", default_engine)
            return [
                {
                    "board_fqbn": b.get("board_fqbn", ""),
                    "board_name": b.get("board_name", ""),
                    "architecture": b.get("architecture", default_arch),
                    "engine": engine,
                    "compilation": b.get("compilation", "⚠️ Unknown"),
                    "emulation": b.get("emulation", "⚠️ Unknown"),
                    "result": b.get("result", "❌ FAIL"),
                }
                for b in data.get("boards", [])
            ]
        except (json.JSONDecodeError, OSError) as exc:
            typer.echo(f"[WARN] Failed to load/parse {json_path}: {exc}", err=True)

    if (md_path := summary_dir / md_filename).exists():
        try:
            return [
                {
                    "board_fqbn": (m.group("fqbn") or "").strip(),
                    "board_name": m.group("name").strip(),
                    "architecture": m.group("arch").strip(),
                    "engine": default_engine,
                    "compilation": m.group("comp").strip(),
                    "emulation": m.group("emu").strip(),
                    "result": f"**{m.group('res').strip()}**",
                }
                for line in md_path.read_text(encoding="utf-8").splitlines()
                if (m := _MD_ROW_PATTERN.match(line.strip()))
            ]
        except OSError as exc:
            typer.echo(f"[WARN] Failed to read {md_path}: {exc}", err=True)
    return []


def generate_consolidated_markdown(simavr_dir: Path, renode_dir: Path, qemu_dir: Path | None = None) -> str:
    """Build unified multi-architecture hardware emulation table."""
    sources = [
        (simavr_dir, "simavr", "simavr (Cycle-Accurate)", "AVR 8-bit"),
        (renode_dir, "renode", "Renode (Instruction-Accurate)", "ARM Cortex-M0+"),
        *(
            []
            if qemu_dir is None
            else [(qemu_dir, "qemu", "QEMU Espressif (Instruction-Accurate)", "Xtensa LX7 (ESP32-S3)")]
        ),
    ]
    all_boards = [
        board
        for sdir, prefix, engine, arch in sources
        for board in _load_engine_boards(sdir, f"{prefix}_summary.json", f"{prefix}_summary.md", engine, arch)
    ]
    header = [
        "### 🔬 Multi-Architecture Hardware Emulation Matrix",
        "",
        "| Board / Target | MCU Architecture | Emulator Engine | Compilation | Emulation (PTY/UART) | Result |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    if not all_boards:
        return "\n".join([*header, "| *(No hardware emulation data found)* | - | - | - | - | ⏭️ SKIPPED |"]) + "\n"
    rows: list[str] = []
    for b in all_boards:
        fqbn = f"<br>`{b['board_fqbn']}`" if b["board_fqbn"] else ""
        res = b["result"] if b["result"].startswith("**") else f"**{b['result']}**"
        rows.append(
            f"| **{b['board_name']}**{fqbn} | {b['architecture']} | {b['engine']} | "
            f"{b['compilation']} | {b['emulation']} | {res} |"
        )
    return "\n".join(header + rows) + "\n"


@app.command()
def main(
    simavr_dir: Annotated[
        Path, typer.Option("--simavr-dir", description="Directory containing simavr logs and summaries")
    ] = Path("simavr-logs"),
    renode_dir: Annotated[
        Path, typer.Option("--renode-dir", description="Directory containing renode logs and summaries")
    ] = Path("renode-logs"),
    qemu_dir: Annotated[
        Path | None, typer.Option("--qemu-dir", description="Directory containing qemu logs and summaries")
    ] = Path("qemu-logs"),
    output: Annotated[
        Path | None, typer.Option("--output", "-o", description="Optional output path for consolidated markdown")
    ] = None,
    step_summary: Annotated[
        bool, typer.Option("--step-summary/--no-step-summary", description="Append report to GITHUB_STEP_SUMMARY")
    ] = True,
) -> None:
    """Consolidate hardware emulation results into single matrix markdown."""
    if workspace := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(workspace)
    markdown_content = generate_consolidated_markdown(simavr_dir, renode_dir, qemu_dir=qemu_dir)
    print(markdown_content)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(markdown_content, encoding="utf-8")
    if step_summary and (env_step_summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        try:
            with Path(env_step_summary).open("a", encoding="utf-8") as f:
                f.write(markdown_content)
        except OSError as exc:
            typer.echo(f"[WARN] Failed to write to GITHUB_STEP_SUMMARY: {exc}", err=True)


if __name__ == "__main__":
    app()
