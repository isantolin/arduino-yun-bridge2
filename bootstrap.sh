#!/usr/bin/env bash
# Bazel-first Arduino Bridge environment; Pigweed sources are resolved by Bzlmod.
# Sourced by the development shell to expose repository-local Python modules
# and ensure the pinned ESP32-S3 Xtensa toolchain is provisioned locally.

_mcubridge_project_root() {
  if [ -n "${BASH_SOURCE[0]:-}" ]; then
    (cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)
  elif [ -n "${ZSH_VERSION:-}" ]; then
    (cd "$(dirname "${(%):-%N}")" >/dev/null 2>&1 && pwd)
  else
    pwd
  fi
}

_mcubridge_provision_xtensa_toolchain() {
  if [ "${MCUBRIDGE_SKIP_XTENSA_TOOLCHAIN:-0}" = "1" ]; then
    return 0
  fi

  _xtensa_dir="${PW_PROJECT_ROOT}/.toolchains/xtensa-esp-elf"
  if [ -x "${_xtensa_dir}/bin/xtensa-esp-elf-g++" ] && [ -s "${_xtensa_dir}/lib/xtensa_esp32s3.so" ]; then
    unset _xtensa_dir
    return 0
  fi

  if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
    unset _xtensa_dir
    return 0
  fi

  (
    set -euo pipefail
    archive="$(mktemp -t xtensa-esp-elf-16.2.0_20261109.XXXXXX.tar.xz)"
    trap 'rm -f "$archive"' EXIT
    url="https://github.com/espressif/crosstool-NG/releases/download/esp-16.2.0_20261109/xtensa-esp-elf-16.2.0_20261109-x86_64-linux-gnu.tar.xz"
    expected_sha256="085098d02d56c7b2c8942ccb3c934b610adb57aa5b687e3fc1fc4e26b8f2fe40"
    echo "[bootstrap] Provisioning pinned Xtensa ESP32-S3 toolchain into ${_xtensa_dir}..."
    curl --fail --location --retry 3 --output "$archive" "$url"
    printf '%s  %s\n' "$expected_sha256" "$archive" | sha256sum --check -
    mkdir -p "$_xtensa_dir"
    tar -xJf "$archive" --strip-components=1 -C "$_xtensa_dir"
  )
  unset _xtensa_dir
}

PW_PROJECT_ROOT="$(_mcubridge_project_root)"
export PW_PROJECT_ROOT
export PYTHONPATH="${PW_PROJECT_ROOT}/typings:${PW_PROJECT_ROOT}/typings/stubs:${PW_PROJECT_ROOT}:${PW_PROJECT_ROOT}/mcubridge:${PW_PROJECT_ROOT}/mcubridge-client-examples:${PW_PROJECT_ROOT}/third_party/avr_pigweed_port/tools/pw_emu_avr/python${PYTHONPATH:+:${PYTHONPATH}}"
_mcubridge_provision_xtensa_toolchain
unset -f _mcubridge_project_root _mcubridge_provision_xtensa_toolchain
