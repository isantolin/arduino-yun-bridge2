#!/usr/bin/env bash
# Prepare the single pinned Bridge Pigweed checkout with the AVR port's reviewed
# compatibility patches before Bzlmod snapshots @pigweed for generated repos.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PIGWEED_ROOT="${ROOT_DIR}/third_party/pigweed"
PORT_ROOT="${ROOT_DIR}/third_party/avr_pigweed_port"
EXPECTED_PIGWEED_SHA="247492d08e49dc912bc60e855b57c542a84257df"

if [[ ! -d "${PIGWEED_ROOT}/.git" && ! -f "${PIGWEED_ROOT}/.git" ]]; then
  echo "ERROR: Bridge Pigweed submodule is missing: ${PIGWEED_ROOT}" >&2
  exit 1
fi
if [[ ! -d "${PORT_ROOT}/patches" ]]; then
  echo "ERROR: AVR port patch directory is missing: ${PORT_ROOT}/patches" >&2
  exit 1
fi

ACTUAL_PIGWEED_SHA="$(git -C "${PIGWEED_ROOT}" rev-parse HEAD)"
if [[ "${ACTUAL_PIGWEED_SHA}" != "${EXPECTED_PIGWEED_SHA}" ]]; then
  echo "ERROR: Unexpected Bridge Pigweed commit ${ACTUAL_PIGWEED_SHA}; expected ${EXPECTED_PIGWEED_SHA}." >&2
  exit 1
fi

for patch in \
  "${PORT_ROOT}/patches/0000-avr-libstdcpp-headers.patch" \
  "${PORT_ROOT}/patches/0001-avr-pw-transfer-and-protobuf.patch"; do
  if [[ ! -f "${patch}" ]]; then
    echo "ERROR: Required reviewed Pigweed patch is missing: ${patch}" >&2
    exit 1
  fi

  if git -C "${PIGWEED_ROOT}" apply --reverse --check "${patch}" >/dev/null 2>&1; then
    echo "[prepare_bridge_pigweed] $(basename "${patch}") already applied."
  elif git -C "${PIGWEED_ROOT}" apply --check "${patch}" >/dev/null 2>&1; then
    git -C "${PIGWEED_ROOT}" apply "${patch}"
    echo "[prepare_bridge_pigweed] Applied $(basename "${patch}")."
  else
    echo "ERROR: $(basename "${patch}") cannot be applied cleanly to pinned Pigweed." >&2
    exit 1
  fi
done

FORMAT_SOURCE="${PIGWEED_ROOT}/pw_string/format.cc"
if grep -q 'std::vsnprintf(' "${FORMAT_SOURCE}"; then
  sed -i 's/std::vsnprintf(/::vsnprintf(/g' "${FORMAT_SOURCE}"
elif ! grep -q '::vsnprintf(' "${FORMAT_SOURCE}"; then
  echo "ERROR: Pinned pw_string/format.cc has no recognized vsnprintf call." >&2
  exit 1
fi

echo "PASS: Bridge Pigweed ${ACTUAL_PIGWEED_SHA} is prepared with the AVR port compatibility patches."
