#!/usr/bin/env python3
"""Bazel-invoked PEP 517 sdist and wheel builder for mcubridge."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from typing import Annotated

import typer

from tools import workspace_root

ROOT = workspace_root(__file__)
app = typer.Typer(description="Build mcubridge sdist and wheel distributions via Bazel Python.", add_completion=False)


@app.command()
def main(
    outdir: Annotated[
        Path,
        typer.Option("--outdir", "-o", description="Output directory for built distributions."),
    ] = Path("dist"),
    no_isolation: Annotated[
        bool,
        typer.Option("--no-isolation/--isolation", description="Reuse Bazel-supplied build dependencies."),
    ] = True,
) -> None:
    """Invoke python -m build to emit sdist and wheel artifacts."""
    target = outdir if outdir.is_absolute() else ROOT / outdir
    target.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "build", "--outdir", str(target), *(["--no-isolation"] if no_isolation else [])]
    if (rc := subprocess.run(cmd, cwd=ROOT, check=False).returncode) != 0:
        raise typer.Exit(code=rc)


if __name__ == "__main__":
    app()
