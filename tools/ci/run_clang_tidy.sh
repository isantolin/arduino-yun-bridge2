#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

# Generate the host, AVR, and Gateway databases without resolving ESP32-S3.
# Xtensa is provisioned only in its dedicated CI job, so include that database
# separately when the hermetic toolchain is available.
bazel run //:compile_commands_ci -- --verbose

# Include ESP32-S3 only when its hermetic Xtensa toolchain is present (for
# example, after the dedicated toolchain-provisioning step in CI).
if [[ -x "${ROOT_DIR}/.toolchains/xtensa-esp-elf/bin/xtensa-esp-elf-g++" ]]; then
  bazel run //:esp32s3_compile_commands -- --verbose
fi
