#!/usr/bin/env bash
# Assert the Bridge imports the port-owned patched Pigweed repository directly.
set -euxo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT_ROOT="${ROOT_DIR}/third_party/avr_pigweed_port"
MODULE="${ROOT_DIR}/MODULE.bazel"
PORT_MODULE="${PORT_ROOT}/MODULE.bazel"
PORT_EXTENSION="${PORT_ROOT}/tools/bazel/pigweed_extension.bzl"
BRIDGE_BUILD="${ROOT_DIR}/mcubridge-library-arduino/BUILD.bazel"

[[ -f "${PORT_MODULE}" && -f "${PORT_EXTENSION}" ]] || {
  echo "ERROR: AVR port does not expose its Pigweed repository extension." >&2
  exit 1
}
grep -Fq '@avr_pigweed_port//tools/bazel:pigweed_extension.bzl' "${MODULE}"
grep -Fq 'pigweed = use_extension' "${MODULE}"
grep -Fq 'pigweed = use_extension' "${PORT_MODULE}"
grep -Fq '_PIGWEED_COMMIT = "247492d08e49dc912bc60e855b57c542a84257df"' "${PORT_EXTENSION}"
grep -Fq 'ctx.execute(' "${PORT_EXTENSION}"
grep -Fq 'git apply' "${PORT_EXTENSION}"
grep -Fq '"@pigweed//pw_transfer:pw_transfer_avr"' "${BRIDGE_BUILD}" || {
  echo "ERROR: Bridge does not consume canonical upstream pw_transfer target." >&2
  exit 1
}
if grep -Eq 'git_override\([[:space:]]*$|module_name = "pigweed"|pigweed_patches|patches/' "${MODULE}"; then
  echo "ERROR: Bridge still owns Pigweed resolution or patches." >&2
  exit 1
fi
if [[ -d "${ROOT_DIR}/tools/bazel/pigweed_patches" ]]; then
  echo "ERROR: Redundant Bridge Pigweed patch directory remains." >&2
  exit 1
fi
if grep -R -n -E '@avr_pigweed_port_transfer|pw_transfer\.bzl|prepare_bridge_pigweed|third_party/pigweed' "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/.github/workflows/ci.yml" "${ROOT_DIR}/tools/ci/arduino_toolchains.sh"; then
  echo "ERROR: legacy Pigweed checkout or generated transfer repository remains." >&2
  exit 1
fi
echo "PASS: AVR port owns Pigweed fetch/patch; Bridge imports the shared repository directly."
