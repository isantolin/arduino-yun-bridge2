#!/usr/bin/env python3
"""Bazel-invoked CI quality, lint, typecheck, and secret-scan runner."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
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
    help="Run repository typecheck, lint, formatting, and secret-scan gates.",
    add_completion=False,
)

_SECRET_PATTERN = re.compile(r"serial_shared_secret.*=.*['\"][^'\"]{8,}['\"]")
_ALLOWED_SECRET_MARKERS = ("6368616e67656d65313233", '""', "''")
_CPP_SUFFIXES = frozenset({".cpp", ".h", ".ino"})


def _run_checked(command: list[str], *, cwd: Path = ROOT) -> None:
    """Execute a command in the workspace root and exit non-zero on failure."""
    print(f"==> Running: {' '.join(command)}", flush=True)
    result = subprocess.run(command, cwd=cwd, check=False)
    if result.returncode != 0:
        raise typer.Exit(code=result.returncode)


def _require_executable(name: str) -> str:
    """Resolve an executable on PATH or fail cleanly."""
    resolved = shutil.which(name)
    if not resolved:
        print(f"::error::Required executable not found in PATH: {name}", file=sys.stderr)
        raise typer.Exit(code=1)
    return resolved


def _collect_cpp_format_targets(root: Path = ROOT) -> list[str]:
    """Collect hand-maintained Arduino C++/header/sketch files for clang-format."""
    roots = (
        root / "mcubridge-library-arduino" / "src",
        root / "mcubridge-library-arduino" / "tests",
        root / "mcubridge-library-arduino" / "examples",
    )
    targets: list[str] = []
    for base in roots:
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in _CPP_SUFFIXES:
                continue
            rel = path.relative_to(root).as_posix()
            if "/src/protocol/" in rel:
                continue
            targets.append(rel)
    return targets


@app.command()
def secrets() -> None:
    """Scan mcubridge/uci-defaults for hardcoded serial_shared_secret literals."""
    print("Checking for hardcoded secrets...")
    uci_defaults = ROOT / "mcubridge" / "uci-defaults"
    if not uci_defaults.is_dir():
        print(f"::error::Directory not found: {uci_defaults}", file=sys.stderr)
        raise typer.Exit(code=1)

    violations: list[str] = []
    for path in sorted(uci_defaults.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if _SECRET_PATTERN.search(line) and not any(marker in line for marker in _ALLOWED_SECRET_MARKERS):
                violations.append(f"{rel}:{line_no}: {line}")

    if violations:
        for finding in violations:
            print(finding)
        print("::error::Hardcoded secret found!", file=sys.stderr)
        raise typer.Exit(code=1)
    print("✅ No hardcoded secrets")


@app.command()
def typecheck() -> None:
    """Run strict pyright and pyrefly static type checks."""
    _run_checked([_require_executable("pyright")])
    _run_checked([_require_executable("pyrefly"), "check"])


@app.command()
def lint(
    fix_cpp: Annotated[
        bool,
        typer.Option(
            "--fix-cpp/--check-cpp",
            help="Run clang-format in-place (--fix-cpp) or check-only (--check-cpp).",
        ),
    ] = True,
) -> None:
    """Run buf format, clang-format, black, ruff, flake8, and vulture checks."""
    _run_checked([_require_executable("buf"), "format", "-d", "tools/protocol", "--exit-code"])

    cpp_files = _collect_cpp_format_targets()
    if cpp_files:
        clang_format_cmd = [_require_executable("clang-format")]
        clang_format_cmd.extend(["-i"] if fix_cpp else ["--dry-run", "--Werror"])
        clang_format_cmd.extend(cpp_files)
        _run_checked(clang_format_cmd)

    _run_checked([sys.executable, "-m", "black", "--check", "--diff", "."])
    _run_checked(
        [
            _require_executable("ruff"),
            "check",
            "mcubridge",
            "mcubridge-client-examples",
            "tools",
            "mcubridge/scripts",
        ]
    )
    _run_checked([_require_executable("flake8")])
    _run_checked([sys.executable, "-m", "vulture"])


if __name__ == "__main__":
    app()
