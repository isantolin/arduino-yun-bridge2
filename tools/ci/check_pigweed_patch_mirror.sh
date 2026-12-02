#!/usr/bin/env bash
# Keep the root-module patch mirror byte-identical to the AVR port's canonical
# patch set. Bzlmod git_override patches must be labels in the root module.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT_DIR="${ROOT_DIR}/third_party/avr_pigweed_port"
ROOT_PATCH_DIR="${ROOT_DIR}/tools/bazel/pigweed_patches"
PORT_PATCH_DIR="${PORT_DIR}/patches"
EXPECTED_PIGWEED_COMMIT="247492d08e49dc912bc60e855b57c542a84257df"

patches=(
  "0000-avr-libstdcpp-headers.patch"
  "0001-avr-pw-transfer-and-protobuf.patch"
  "0002-avr-module-and-vsnprintf.patch"
  "0003b-avr-pw-transfer-bazel-targets.patch"
)

for patch in "${patches[@]}"; do
  if [[ ! -f "${ROOT_PATCH_DIR}/${patch}" || ! -f "${PORT_PATCH_DIR}/${patch}" ]]; then
    echo "ERROR: Missing canonical or root Bzlmod mirror: ${patch}" >&2
    exit 1
  fi
  if ! cmp -s "${PORT_PATCH_DIR}/${patch}" "${ROOT_PATCH_DIR}/${patch}"; then
    echo "ERROR: Bridge Bzlmod patch mirror diverges from AVR port: ${patch}" >&2
    diff -u "${PORT_PATCH_DIR}/${patch}" "${ROOT_PATCH_DIR}/${patch}" || true
    exit 1
  fi
done

for patch in "${patches[@]}"; do
  if ! grep -Fq "@@//tools/bazel/pigweed_patches:${patch}" "${ROOT_DIR}/MODULE.bazel" ||
     ! grep -Fq "//patches:${patch}" "${PORT_DIR}/MODULE.bazel"; then
    echo "ERROR: Bridge and AVR port Bzlmod overrides must apply the same patch set: ${patch}" >&2
    exit 1
  fi
done

if ! grep -Fq "commit = \"${EXPECTED_PIGWEED_COMMIT}\"" "${ROOT_DIR}/MODULE.bazel" ||
   ! grep -Fq "commit = \"${EXPECTED_PIGWEED_COMMIT}\"" "${PORT_DIR}/MODULE.bazel"; then
  echo "ERROR: Bridge and AVR port must resolve the same pinned Pigweed commit." >&2
  exit 1
fi

for module in "${ROOT_DIR}/MODULE.bazel" "${PORT_DIR}/MODULE.bazel"; do
  if ! grep -Fq 'bazel_dep(name = "avr_libstdcpp", version = "0.1.0")' "${module}"; then
    echo "ERROR: Both modules must use the canonical avr_libstdcpp apparent repository name." >&2
    exit 1
  fi
  if ! grep -Fq 'path = "third_party/avr_pigweed_port/tools/bazel/avr_libstdcpp_module"' "${module}" &&
     ! grep -Fq 'path = "tools/bazel/avr_libstdcpp_module"' "${module}"; then
    echo "ERROR: Both modules must resolve the same avr_libstdcpp module." >&2
    exit 1
  fi
done

echo "PASS: One Pigweed revision and one AVR libstdc++ module; root patch mirrors match the port."
