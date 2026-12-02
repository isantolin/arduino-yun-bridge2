#!/usr/bin/env bash
# Assert the Bridge consumes the AVR port public Bzlmod targets directly.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT_ROOT="${ROOT_DIR}/third_party/avr_pigweed_port"
MODULE="${ROOT_DIR}/MODULE.bazel"
BRIDGE_BUILD="${ROOT_DIR}/mcubridge-library-arduino/BUILD.bazel"
[[ -f "${PORT_ROOT}/MODULE.bazel" ]] || { echo "ERROR: AVR port Bzlmod module is missing." >&2; exit 1; }
grep -Fq 'module_name = "pigweed"' "${MODULE}"
grep -Fq '//tools/bazel/pigweed_patches:0003b-avr-pw-transfer-bazel-targets.patch' "${MODULE}"
grep -Fq '"@pigweed//pw_transfer:pw_transfer_avr"' "${BRIDGE_BUILD}" || { echo "ERROR: Bridge does not consume canonical upstream pw_transfer target." >&2; exit 1; }
for patch in 0000-avr-libstdcpp-headers.patch 0001-avr-pw-transfer-and-protobuf.patch 0002-avr-module-and-vsnprintf.patch 0003b-avr-pw-transfer-bazel-targets.patch; do
  cmp -s "${ROOT_DIR}/tools/bazel/pigweed_patches/${patch}" "${PORT_ROOT}/patches/${patch}" || {
    echo "ERROR: Bridge Pigweed patch mirror differs from AVR port: ${patch}" >&2
    exit 1
  }
done
if grep -R -n -E '@avr_pigweed_port_transfer|pw_transfer\.bzl|prepare_bridge_pigweed|third_party/pigweed' "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/.github/workflows/ci.yml" "${ROOT_DIR}/tools/ci/arduino_toolchains.sh"; then
  echo "ERROR: legacy Pigweed checkout or generated transfer repository remains." >&2
  exit 1
fi
echo "PASS: Bridge resolves one patched upstream Pigweed tree and consumes port targets directly."
