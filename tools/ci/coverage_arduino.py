#!/usr/bin/env python3
"""Run Bazel C++ host coverage for McuBridge Arduino library and enforce LCOV gates."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT_DIR = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)
DEFAULT_OUTPUT_ROOT = ROOT_DIR / "coverage" / "arduino"
HOST_TEST_SUITE = "//mcubridge-library-arduino:host_tests"
# Match gcovr --exclude-branches-by-pattern rule for fatal assert macros.
FATAL_ASSERT_RE = re.compile(r"\bPW_(?:D?ASSERT|D?CHECK[A-Z_]*)\s*\(")


def _include_source(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return "mcubridge-library-arduino/src/" in normalized and not (
        normalized.endswith(".h") or ".pb.c" in normalized or "/protocol/" in normalized
    )


def _find_lcov_report(root: Path) -> Path:
    bazel_out = root / "bazel-out"
    for candidate in sorted(bazel_out.rglob("_coverage_report.dat")):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    raise RuntimeError("Bazel did not produce an LCOV coverage report under bazel-out")


def evaluate_lcov(
    report_path: Path,
    summary_path: Path,
    min_line: float,
    min_branch: float,
    min_function: float,
) -> bool:
    minima = {"line": min_line, "branch": min_branch, "function": min_function}
    totals = {"line": [0, 0], "branch": [0, 0], "function": [0, 0]}
    source = ""
    source_lines: list[str] = []
    functions: dict[str, int] = {}
    declared_functions: set[str] = set()
    per_file_rows: list[str] = []
    line_total = line_hit = branch_total = branch_hit = 0

    def finish_file() -> None:
        if not source or not _include_source(source):
            return
        fn_total = len(declared_functions)
        fn_hit = sum(functions.get(name, 0) > 0 for name in declared_functions)
        totals["line"][0] += line_total
        totals["line"][1] += line_hit
        totals["branch"][0] += branch_total
        totals["branch"][1] += branch_hit
        totals["function"][0] += fn_total
        totals["function"][1] += fn_hit
        lp = 100.0 if line_total == 0 else 100.0 * line_hit / line_total
        bp = 100.0 if branch_total == 0 else 100.0 * branch_hit / branch_total
        fp = 100.0 if fn_total == 0 else 100.0 * fn_hit / fn_total
        per_file_rows.append(
            f"  {source}: line {lp:5.1f}% ({line_hit}/{line_total}), "
            f"branch {bp:5.1f}% ({branch_hit}/{branch_total}), "
            f"func {fp:5.1f}% ({fn_hit}/{fn_total})"
        )

    for raw in report_path.read_text(encoding="utf-8").splitlines():
        if raw.startswith("SF:"):
            finish_file()
            source = raw[3:]
            src_path = Path(source)
            source_lines = src_path.read_text(encoding="utf-8").splitlines() if src_path.is_file() else []
            functions = {}
            declared_functions = set()
            line_total = line_hit = branch_total = branch_hit = 0
        elif raw.startswith("FN:"):
            parts = raw[3:].split(",", 1)
            if len(parts) == 2:
                declared_functions.add(parts[1])
        elif raw.startswith("FNDA:"):
            parts = raw[5:].split(",", 1)
            if len(parts) == 2:
                functions[parts[1]] = int(parts[0])
        elif raw.startswith("DA:"):
            parts = raw[3:].split(",")
            if len(parts) >= 2:
                line_total += 1
                line_hit += int(parts[1]) > 0
        elif raw.startswith("BRDA:"):
            parts = raw[5:].split(",")
            if len(parts) == 4 and parts[3] != "-":
                lineno = int(parts[0])
                if 0 < lineno <= len(source_lines) and FATAL_ASSERT_RE.search(source_lines[lineno - 1]):
                    continue
                branch_total += 1
                branch_hit += int(parts[3]) > 0
    finish_file()

    lines: list[str] = []
    failed = False
    for key in ("line", "branch", "function"):
        hit, total = totals[key][1], totals[key][0]
        percentage = 100.0 if total == 0 else 100.0 * hit / total
        lines.append(f"{key.title()} coverage: {percentage:.2f}% ({hit}/{total}), required >= {minima[key]:.2f}%")
        failed |= percentage < minima[key]
    text = "\n".join(lines) + "\n"
    summary_path.write_text(text, encoding="utf-8")
    if per_file_rows:
        print("\n".join(per_file_rows))
    print(text, end="")
    return not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--min-line", type=float, default=float(os.environ.get("ARDUINO_COVERAGE_MIN_LINE", "95")))
    parser.add_argument("--min-branch", type=float, default=float(os.environ.get("ARDUINO_COVERAGE_MIN_BRANCH", "95")))
    parser.add_argument(
        "--min-function",
        type=float,
        default=float(os.environ.get("ARDUINO_COVERAGE_MIN_FUNCTION", "95")),
    )
    args = parser.parse_args(argv)
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(ROOT_DIR)

    if shutil.which("bazel") is None:
        print("[host-cpp] ERROR: Bazel/Bazelisk is required for Pigweed pw_unit_test.", file=sys.stderr)
        return 127

    args.output_root.mkdir(parents=True, exist_ok=True)
    print("[host-cpp] Running Pigweed pw_unit_test suites with Bazel coverage...", flush=True)
    subprocess.run(
        [
            "bazel",
            "coverage",
            "--config=arduino_host",
            HOST_TEST_SUITE,
            "--combined_report=lcov",
            "--instrumentation_filter=//mcubridge-library-arduino",
            "--test_output=errors",
            "--keep_going",
        ],
        cwd=ROOT_DIR,
        check=True,
    )

    report = _find_lcov_report(ROOT_DIR)
    target_info = args.output_root / "coverage.info"
    shutil.copyfile(report, target_info)
    passed = evaluate_lcov(
        target_info,
        args.output_root / "summary.txt",
        args.min_line,
        args.min_branch,
        args.min_function,
    )
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"[host-cpp] ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
