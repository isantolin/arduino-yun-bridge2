#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

# Generate independent databases so clang-tidy uses each platform's exact
# compile flags instead of collapsing AVR and host commands for the same file.
for target in \
    //:gateway_compile_commands \
    //:arduino_compile_commands \
    //:avr_compile_commands; do
  bazel run "${target}" -- --verbose
done

# Include ESP32-S3 only when its hermetic Xtensa toolchain is available.
if [[ -x "${ROOT_DIR}/.toolchains/xtensa-esp-elf/bin/xtensa-esp-elf-g++" ]]; then
  bazel run //:esp32s3_compile_commands -- --verbose
fi

python3 tools/ci/run_clang_tidy.py
