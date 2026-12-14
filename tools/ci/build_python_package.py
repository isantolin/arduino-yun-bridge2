#!/usr/bin/env python3
"""Bazel-invoked PEP 517 sdist and wheel builder for mcubridge."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Annotated

import typer

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)

app = typer.Typer(
    help="Build mcubridge sdist and wheel distributions via the hermetic Bazel Python toolchain.",
    add_completion=False,
)


@app.command()
def main(
    outdir: Annotated[
        Path,
        typer.Option("--outdir", "-o", help="Output directory for built distributions."),
    ] = Path("dist"),
    no_isolation: Annotated[
        bool,
        typer.Option(
            "--no-isolation/--isolation",
            help="Reuse Bazel-supplied build dependencies without creating an isolated virtualenv.",
        ),
    ] = True,
) -> None:
    """Invoke python -m build to emit sdist and wheel artifacts."""
    resolved_outdir = outdir if outdir.is_absolute() else ROOT / outdir
    resolved_outdir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "build", "--outdir", str(resolved_outdir)]
    if no_isolation:
        cmd.append("--no-isolation")
    result = subprocess.run(cmd, cwd=ROOT, check=False)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


if __name__ == "__main__":
    app()
