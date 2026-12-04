#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

# Pigweed's generator queries the actual Bazel actions and emits one
# compile_commands.json per configured platform under .compile_commands/.
# This replaces manually staged Arduino/Pigweed headers and hand-written
# compiler flags, which could drift from the production Bazel graph.
bazel run //:compile_commands -- --verbose

python3 - <<'PY'
import json
import shlex
import subprocess
from pathlib import Path

root = Path.cwd().resolve()
database_root = root / ".compile_commands"
source_roots = (
    root / "mcubridge-library-arduino" / "src",
    root / "mcubridge-gateway-cpp" / "src",
    root / "tools" / "arduino_stub",
)
extensions = {".cc", ".cpp", ".cxx", ".c++"}
databases = sorted(database_root.rglob("compile_commands.json"))
if not databases:
    raise SystemExit(
        f"No Pigweed Bazel compilation databases found under {database_root}"
    )

checked = 0
for database in databases:
    entries = json.loads(database.read_text(encoding="utf-8"))
    # Bazel's GCC actions include this GCC-only flag. clang-tidy uses Clang
    # to parse the same command database, so remove only the incompatible
    # driver option while preserving every target include/define/optimization.
    for entry in entries:
        if "arguments" in entry:
            entry["arguments"] = [
                arg for arg in entry["arguments"]
                if arg != "-fno-canonical-system-headers"
            ]
        elif "command" in entry:
            args = shlex.split(entry["command"])
            args = [
                arg for arg in args
                if arg != "-fno-canonical-system-headers"
            ]
            entry["command"] = shlex.join(args)
    database.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    sources = set()
    for entry in entries:
        source = Path(entry["file"])
        if not source.is_absolute():
            source = Path(entry["directory"]) / source
        source = source.resolve()
        if source.suffix not in extensions:
            continue
        if any(source.is_relative_to(source_root) for source_root in source_roots):
            sources.add(source)

    if not sources:
        continue

    ordered_sources = sorted(sources)
    print(
        f"[clang-tidy] {database.parent.relative_to(root)}: "
        f"checking {len(ordered_sources)} Bazel translation units",
        flush=True,
    )
    subprocess.run(
        ["clang-tidy", "--quiet", "-p", str(database.parent)]
        + [str(source) for source in ordered_sources],
        cwd=root,
        check=True,
    )
    checked += len(ordered_sources)

if checked == 0:
    raise SystemExit(
        "Pigweed compile-command databases contained no Bridge/Gateway C++ sources"
    )

print(f"[clang-tidy] Checked {checked} Bazel translation units.")
PY
