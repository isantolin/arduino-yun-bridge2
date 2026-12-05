#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

# Generate host, AVR, and Gateway compilation databases. The aggregate target
# deliberately excludes ESP32-S3 because Xtensa is provisioned in its own job.
bazel run //:compile_commands_ci -- --verbose

# Add ESP32-S3 when its hermetic Xtensa toolchain is available.
if [[ -x "${ROOT_DIR}/.toolchains/xtensa-esp-elf/bin/xtensa-esp-elf-g++" ]]; then
  bazel run //:esp32s3_compile_commands -- --verbose
fi

# Analyze each source with the exact compiler flags from its platform database.
python3 tools/ci/run_clang_tidy.py
