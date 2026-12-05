#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

# Generate compile commands per configured platform. The aggregate target also
# resolves ESP32-S3 and therefore requires the Xtensa SDK/toolchain, which is
# intentionally provisioned only in its dedicated CI job.
for target in \
    //:gateway_compile_commands \
    //:arduino_compile_commands \
    //:avr_compile_commands; do
  bazel run "${target}" -- --verbose
done

# Include ESP32-S3 only when its hermetic Xtensa toolchain is present (for
# example, after the dedicated toolchain-provisioning step in CI).
if [[ -x "${ROOT_DIR}/.toolchains/xtensa-esp-elf/bin/xtensa-esp-elf-g++" ]]; then
  bazel run //:esp32s3_compile_commands -- --verbose
fi
