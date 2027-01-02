#!/usr/bin/env python3
"""Automated Test Integrity Auditor (SIL-2 / MIL-SPEC).

Enforces Rule 5 zero test-only hooks compliance across Python production and test suites.
Python/C++ test assertion, boolean identity, tautology, and discarded call checks are
delegated to Semgrep (.semgrep.yml) and Ruff (B018, PT).
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator, Sequence
import io
import os
from pathlib import Path
import re
import sys
import tokenize
from typing import Annotated

import typer

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)

_DOTTED_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_DYNAMIC_DISPATCH_PREFIXES = (
    "__",
    "ubus_handle_",
    "on_mcu_",
    "_on_mcu_",
    "on_enter_",
    "on_exit_",
)

IGNORED_IDENTIFIERS = {
    "min",
    "max",
    "get",
    "set",
    "reset",
    "begin",
    "end",
    "clear",
    "write",
    "read",
    "run",
    "close",
    "open",
    "start",
    "stop",
    "connect",
    "disconnect",
    "process",
    "update",
    "build",
    "parse",
    "format",
    "render",
    "create",
    "send",
    "receive",
    "flush",
}

ALLOWLIST_PY_HELPERS = {
    # Documented public GatewayClient SDK methods (ADR-0007 / ADR-0008) not yet exercised
    # by a standalone script under mcubridge-client-examples/examples/.
    "push_file_to_device",
    "fetch_file_from_device",
}


app = typer.Typer(
    description="Audit Python production and test suites for Rule 5 test-only hooks.",
    add_completion=False,
)


def _iter_python_files(dirs: Sequence[Path]) -> list[Path]:
    """Collect sorted non-generated Python files under the given directories."""
    files: list[Path] = []
    for directory in dirs:
        if not directory.exists():
            continue
        files.extend(
            path
            for path in sorted(directory.rglob("*.py"))
            if not path.name.endswith(("_pb2.py", "_grpc.py", "_pb2.pyi"))
        )
    return files


def _collect_docstring_nodes(tree: ast.AST) -> set[ast.AST]:
    """Collect AST Constant nodes that serve as module, class, or function docstrings."""
    docstrings: set[ast.AST] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            docstrings.add(node.body[0].value)
    return docstrings


def _count_code_identifiers(
    content: str,
    *,
    tree: ast.AST | None = None,
    include_dispatch_strings: bool = False,
) -> Counter[str]:
    """Count Python identifier tokens (excluding comments/docstrings) and optional dispatch strings."""
    counts: Counter[str] = Counter(
        tok.string for tok in tokenize.generate_tokens(io.StringIO(content).readline) if tok.type == tokenize.NAME
    )
    if include_dispatch_strings:
        parsed_tree = tree if tree is not None else ast.parse(content)
        docstrings = _collect_docstring_nodes(parsed_tree)
        for node in ast.walk(parsed_tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node not in docstrings
                and _DOTTED_IDENTIFIER_RE.fullmatch(node.value)
            ):
                counts.update(node.value.split("."))
    return counts


def _iter_module_and_class_defs(
    body: Sequence[ast.stmt],
) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Yield module-level and class-level functions, methods, and classes."""
    for stmt in body:
        if isinstance(stmt, ast.ClassDef):
            yield stmt
            yield from _iter_module_and_class_defs(stmt.body)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt


def audit_test_only_hooks(root: Path | None = None) -> list[str]:
    """Scan production code for classes, methods, and functions called exclusively from tests (Rule 5)."""
    findings: list[str] = []
    print("Auditing test-only hooks and dead backdoors (Rule 5)...")
    target_root = root or ROOT

    py_prod_def_files = _iter_python_files(
        (
            target_root / "mcubridge" / "mcubridge",
            target_root / "mcubridge-client-examples" / "mcubridge_client",
        )
    )
    py_prod_consumer_files = _iter_python_files(
        (
            target_root / "mcubridge-client-examples" / "examples",
            target_root / "mcubridge" / "scripts",
        )
    )
    py_test_files = _iter_python_files(
        (
            target_root / "mcubridge" / "tests",
            target_root / "mcubridge-client-examples" / "tests",
        )
    )

    parsed_prod_defs: list[tuple[Path, ast.Module, Counter[str]]] = []
    total_prod_counts: Counter[str] = Counter()
    for pfile in py_prod_def_files:
        try:
            content = pfile.read_text(encoding="utf-8")
            tree = ast.parse(content, filename=str(pfile))
            file_counts = _count_code_identifiers(content, tree=tree, include_dispatch_strings=True)
        except (OSError, SyntaxError, UnicodeDecodeError, tokenize.TokenError):
            continue
        parsed_prod_defs.append((pfile, tree, file_counts))
        total_prod_counts += file_counts

    for cfile in py_prod_consumer_files:
        try:
            content = cfile.read_text(encoding="utf-8")
            total_prod_counts += _count_code_identifiers(content, include_dispatch_strings=True)
        except (OSError, SyntaxError, UnicodeDecodeError, tokenize.TokenError):
            continue

    total_test_counts: Counter[str] = Counter()
    for tfile in py_test_files:
        try:
            content = tfile.read_text(encoding="utf-8")
            total_test_counts += _count_code_identifiers(content, include_dispatch_strings=False)
        except (OSError, SyntaxError, UnicodeDecodeError, tokenize.TokenError):
            continue

    for pfile, tree, file_counts in parsed_prod_defs:
        for node in _iter_module_and_class_defs(tree.body):
            name = node.name
            if (
                name.startswith(_DYNAMIC_DISPATCH_PREFIXES)
                or name in IGNORED_IDENTIFIERS
                or len(name) < 4
                or name in ALLOWLIST_PY_HELPERS
            ):
                continue

            prod_count = total_prod_counts[name]
            file_count = file_counts[name]
            test_count = total_test_counts[name]

            if prod_count == file_count == 1 and test_count > 0:
                kind = "class" if isinstance(node, ast.ClassDef) else "function/method"
                findings.append(
                    f"[{pfile.relative_to(target_root)}:{node.lineno}] Rule 5 Violation: "
                    f"Production {kind} '{name}' is only invoked from test suites."
                )

    return findings


@app.command()
def main(
    strict: Annotated[
        bool, typer.Option("--strict/--no-strict", description="Exit with code 1 if integrity violations are found.")
    ] = True,
) -> None:
    """Execute automated test integrity audit across Python test suites."""
    all_findings = audit_test_only_hooks()
    print("\n--- TEST INTEGRITY AUDIT RESULTS ---")
    if not all_findings:
        print("✅ Zero test-only hooks or dead backdoors detected in production code (Rule 5 compliant).")
        return

    print(f"❌ Found {len(all_findings)} test integrity violation(s):")
    for f in all_findings:
        print(f"  {f}\n::error::{f}")
    if strict:
        sys.exit(1)


if __name__ == "__main__":
    app()
