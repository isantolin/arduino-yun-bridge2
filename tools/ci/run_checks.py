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

from tools import workspace_root

ROOT = workspace_root(__file__)
app = typer.Typer(
    description="Run repository typecheck, lint, formatting, and secret-scan gates.",
    add_completion=False,
)

_SECRET_PATTERN = re.compile(r"serial_shared_secret.*=.*['\"][^'\"]{8,}['\"]")
_ALLOWED_SECRET_MARKERS = ("6368616e67656d65313233", '""', "''")
_CPP_SUFFIXES = frozenset({".cc", ".cpp", ".h", ".ino"})


def _run_checked(command: list[str], *, cwd: Path = ROOT) -> None:
    print(f"==> Running: {' '.join(command)}", flush=True)
    if (rc := subprocess.run(command, cwd=cwd, check=False).returncode) != 0:
        raise typer.Exit(code=rc)


def _require_executable(name: str) -> str:
    if resolved := shutil.which(name):
        return resolved
    print(f"::error::Required executable not found in PATH: {name}", file=sys.stderr)
    raise typer.Exit(code=1)


def _resolve_tool(env_var: str, fallback: str) -> str:
    if (configured := os.environ.get(env_var)) and (candidate := Path(configured)).is_file():
        return str(candidate.resolve())
    return _require_executable(fallback)


def _collect_cpp_format_targets(root: Path = ROOT) -> list[str]:
    roots = (
        *(root / "mcubridge-library-arduino" / sub for sub in ("src", "tests", "examples")),
        *(root / "mcubridge-gateway-cpp" / sub for sub in ("src", "tests")),
    )
    return [
        rel
        for base in roots
        if base.is_dir()
        for path in sorted(base.rglob("*"))
        if path.is_file()
        and path.suffix in _CPP_SUFFIXES
        and "/src/protocol/" not in (rel := path.relative_to(root).as_posix())
    ]


@app.command()
def secrets() -> None:
    """Scan mcubridge/uci-defaults for hardcoded serial_shared_secret literals."""
    print("Checking for hardcoded secrets...")
    uci_defaults = ROOT / "mcubridge" / "uci-defaults"
    if not uci_defaults.is_dir():
        print(f"::error::Directory not found: {uci_defaults}", file=sys.stderr)
        raise typer.Exit(code=1)

    violations = [
        f"{path.relative_to(ROOT).as_posix()}:{line_no}: {line}"
        for path in sorted(uci_defaults.rglob("*"))
        if path.is_file()
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if _SECRET_PATTERN.search(line) and not any(m in line for m in _ALLOWED_SECRET_MARKERS)
    ]
    if violations:
        print("\n".join(violations))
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
        typer.Option("--fix-cpp/--check-cpp", description="Run clang-format in-place or check-only."),
    ] = False,
) -> None:
    """Run buf format, clang-format, black, ruff, flake8, and vulture checks."""
    _run_checked([_resolve_tool("BUF_BIN", "buf"), "format", "-d", "tools/protocol", "--exit-code"])
    if cpp_files := _collect_cpp_format_targets():
        mode = ["-i"] if fix_cpp else ["--dry-run", "--Werror"]
        _run_checked([_resolve_tool("CLANG_FORMAT_BIN", "clang-format"), *mode, *cpp_files])
    _run_checked([sys.executable, "-m", "black", "--check", "--diff", "."])
    _run_checked(
        [
            _resolve_tool("RUFF_BIN", "ruff"),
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
