#!/usr/bin/env bash
# Assert the Bridge uses one Pigweed source and preserves the port-owned patch set.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT_ROOT="${ROOT_DIR}/third_party/avr_pigweed_port"
MODULE="${ROOT_DIR}/MODULE.bazel"
PORT_MODULE="${PORT_ROOT}/MODULE.bazel"
PORT_PATCHES="${PORT_ROOT}/patches"
BRIDGE_BUILD="${ROOT_DIR}/mcubridge-library-arduino/BUILD.bazel"

fail() { echo "ERROR: $*" >&2; exit 1; }
require_grep() { grep -Fq "$1" "$2" || fail "$3"; }
forbid_grep() { local msg="$1"; shift; if grep "$@"; then fail "$msg"; fi; }
forbid_paths() { local msg="$1"; shift; for p in "$@"; do [[ ! -e "$p" ]] || fail "${msg}: ${p}"; done; }

# Submodule gitlink and Bzlmod pin must identify the exact same immutable tree.
PORT_CHECKOUT_SHA="$(git -C "${PORT_ROOT}" rev-parse HEAD)"
PORT_BZLMOD_SHA="$(sed -n '/module_name = "avr_pigweed_port"/,/^)/ s/.*commit = "\([0-9a-f]\{40\}\)".*/\1/p' "${MODULE}")"
[[ -n "${PORT_BZLMOD_SHA}" && "${PORT_CHECKOUT_SHA}" == "${PORT_BZLMOD_SHA}" ]] || \
  fail "AVR port gitlink (${PORT_CHECKOUT_SHA}) and Bzlmod pin (${PORT_BZLMOD_SHA:-missing}) differ."

[[ -f "${PORT_MODULE}" && \
   -f "${PORT_PATCHES}/0001-avr-16bit-freestanding-fixes.patch" && \
   -f "${PORT_PATCHES}/0002-pw-transfer-cooperative-mode.patch" ]] || \
  fail "AVR port is missing one or more canonical Pigweed patches."

forbid_paths "superseded Pigweed patch remains in AVR port" \
  "${PORT_PATCHES}/0000-avr-libstdcpp-headers.patch" \
  "${PORT_PATCHES}/0002-avr-bzlmod-repository-mapping.patch" \
  "${PORT_PATCHES}/0003b-avr-pw-transfer-bazel-targets.patch" \
  "${PORT_PATCHES}/0003c-cooperative-transfer-registration.patch" \
  "${PORT_PATCHES}/0004-avr-pw-string-vsnprintf.patch"

require_grep 'bazel_dep(name = "pigweed", version = "0.0.1")' "${MODULE}" "Pigweed bazel_dep missing."
require_grep 'remote = "https://pigweed.googlesource.com/pigweed/pigweed.git"' "${MODULE}" "Pigweed remote mismatch."
require_grep 'commit = "247492d08e49dc912bc60e855b57c542a84257df"' "${MODULE}" "Pigweed commit mismatch."
require_grep '"//third_party/avr_pigweed_port/patches:0001-avr-16bit-freestanding-fixes.patch"' "${MODULE}" "Missing patch 0001."
require_grep '"//third_party/avr_pigweed_port/patches:0002-pw-transfer-cooperative-mode.patch"' "${MODULE}" "Missing patch 0002."
require_grep '"@avr_pigweed_port//tools/bazel/avr_toolchain:avr_toolchain_linux_x86"' "${MODULE}" \
  "Bridge does not register the port AVR toolchain wrapping avr_libstdcpp headers."

extract_pigweed_patches() {
  awk '
    /git_override[(]/ { in_override = 1; is_pigweed = 0 }
    /module_name = "pigweed"/ && in_override { is_pigweed = 1 }
    /patches = [[]/ { if (is_pigweed) in_patches = 1; next }
    in_patches && /],/ { exit }
    in_patches && /[.]patch"/ { p = $0; sub(/^.*[/]/, "", p); sub(/".*$/, "", p); print p }
    /^)/ && in_override { in_override = 0; is_pigweed = 0 }
  ' "$1"
}
diff -u <(extract_pigweed_patches "${PORT_MODULE}") <(extract_pigweed_patches "${MODULE}") || \
  fail "Bridge and AVR port apply different Pigweed patch manifests or ordering."

# Nanopb generator/runtime and Arduino library: one pinned upstream source via Bzlmod.
PORT_NANOPB_REVISION="$(cat "${PORT_ROOT}/tools/ci/nanopb_revision.txt")"
for module_file in "${MODULE}" "${PORT_MODULE}"; do
  require_grep 'bazel_dep(name = "nanopb", version = "0.4.9.3")' "${module_file}" \
    "Nanopb Bzlmod dependency is missing from ${module_file}."
  require_grep "commit = \"${PORT_NANOPB_REVISION}\"" "${module_file}" \
    "Nanopb source pin differs from the AVR port revision in ${module_file}."
done
require_grep '"@nanopb//:nanopb"' "${BRIDGE_BUILD}" "Bridge does not consume the canonical Nanopb runtime target."
require_grep 'version=0.4.9.3' "${PORT_ROOT}/arduino/Nanopb/library.properties" \
  "exported Arduino Nanopb library is not aligned to 0.4.9.3."
forbid_grep "redundant pip Nanopb generator dependency remains; Bzlmod owns the canonical generator/runtime." \
  -R -n -E 'nanopb==[0-9]' "${ROOT_DIR}/requirements/runtime.toml" \
  "${ROOT_DIR}/.github/workflows/build-apk.yml" "${ROOT_DIR}/.github/workflows/publish-packages.yml"
require_grep 'PB_CONVERT_DOUBLE_FLOAT 1' "${PORT_ROOT}/tools/export_arduino_library.py" \
  "AVR Nanopb double conversion is not owned by the port exporter."
forbid_grep "a second Bridge-local Nanopb runtime remains." \
  -R -n -E 'nanopb_c|nanopb_core|NANOPB_CORE_FILES|NANOPB_VERSION|install_nanopb_core' \
  "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/requirements/runtime.toml" "${ROOT_DIR}/tools/audit/sync_runtime_deps.py"

# Shared rules_cc and avr_libstdcpp alignment.
PORT_STDLIB_ROOT="${PORT_ROOT}/tools/bazel/avr_libstdcpp_module"
PORT_STDLIB_MODULE="${PORT_STDLIB_ROOT}/MODULE.bazel"
for module_file in "${MODULE}" "${PORT_MODULE}" "${PORT_STDLIB_MODULE}"; do
  require_grep 'bazel_dep(name = "rules_cc", version = "0.2.30")' "${module_file}" \
    "rules_cc version is not aligned at 0.2.30 in ${module_file}."
done
for module_file in "${MODULE}" "${PORT_MODULE}"; do
  require_grep 'bazel_dep(name = "avr_libstdcpp", version = "0.1.0")' "${module_file}" \
    "AVR libstdc++ module version is not aligned in ${module_file}."
done
require_grep 'module_name = "avr_libstdcpp"' "${MODULE}" \
  "Bridge does not override AVR libstdc++ with the port-owned module."
require_grep 'path = "third_party/avr_pigweed_port/tools/bazel/avr_libstdcpp_module"' "${MODULE}" \
  "Bridge resolves a second or non-canonical AVR libstdc++ module."
require_grep 'remote = "https://github.com/modm-io/avr-libstdcpp.git"' "${PORT_STDLIB_MODULE}" \
  "port-owned AVR libstdc++ source is not the canonical upstream repository."
require_grep 'commit = "90ddfd4a402702d4487f1db9c441e7e1009ee7a1"' "${PORT_STDLIB_MODULE}" \
  "AVR libstdc++ upstream source pin changed; review and align both roots."
[[ "$(grep -Fc '"@avr_libstdcpp//:avr_libstdcpp"' "${BRIDGE_BUILD}")" -eq 1 ]] || \
  fail "Bridge must declare the canonical AVR libstdc++ exactly once, on bridge_lib."
require_grep '"@avr_libstdcpp//:avr_libstdcpp"' "${PORT_ROOT}/BUILD.bazel" \
  "AVR port firmware does not link the canonical AVR libstdc++ target."
require_grep 'build:avr --cxxopt=-std=gnu++20' "${ROOT_DIR}/.bazelrc" \
  "Bridge AVR configuration is not aligned to the C++20 firmware dialect."
require_grep 'build:avr_target --cxxopt=-std=gnu++20' "${PORT_ROOT}/.bazelrc" \
  "AVR port target configuration is not aligned to the C++20 firmware dialect."

# Shared pw_chrono_mcu SystemClock & cooperative timer checks.
PORT_CHRONO_BUILD="${PORT_ROOT}/pw_chrono_mcu/BUILD.bazel"
[[ -f "${PORT_ROOT}/pw_chrono_mcu/public_overrides/pw_chrono_backend/system_clock_config.h" ]] || \
  fail "shared MCU SystemClock configuration is missing from the AVR port."
forbid_paths "duplicate AVR/Bridge SystemClock configuration remains outside pw_chrono_mcu" \
  "${PORT_ROOT}/pw_chrono_avr" "${ROOT_DIR}/tools/pw_chrono_arduino"
require_grep 'Counter32Extender' "${PORT_ROOT}/pw_chrono_mcu/src/system_clock_avr.cpp" \
  "shared SystemClock backend must reuse pw_chrono_mcu::Counter32Extender."
forbid_paths "duplicate Arduino SystemClock translation unit remains in the AVR port" \
  "${PORT_ROOT}/pw_chrono_mcu/src/system_clock_arduino.cpp"
require_grep '@avr_pigweed_port//pw_chrono_mcu:pw_chrono_mcu_system_clock_arduino' "${ROOT_DIR}/BUILD.bazel" \
  "Bridge does not consume the port-owned Arduino SystemClock backend."
if grep -A8 -F 'name = "pw_chrono_cooperative_system_timer"' "${PORT_CHRONO_BUILD}" | grep -Fq ':pw_chrono_avr_system_clock'; then
  fail "cooperative timer is coupled to a concrete AVR clock backend."
fi

forbid_paths "duplicate non-Bazel Arduino build script remains" \
  "${ROOT_DIR}/tools/ci/arduino_toolchains.sh" \
  "${ROOT_DIR}/tools/ci/compile_firmware.sh" \
  "${ROOT_DIR}/tools/ci/ci_arduino.sh"
forbid_grep "legacy pw_peripheral_backends staging include hack remains in Bridge sources." \
  -R -n -F 'pw_peripheral_backends/' "${ROOT_DIR}/mcubridge-library-arduino/src"
for required_target in 'name = "avr_examples"' 'name = "esp32s3_examples"'; do
  require_grep "${required_target}" "${BRIDGE_BUILD}" \
    "Bridge Bazel build does not expose canonical example target (${required_target})."
done
require_grep '@avr_pigweed_port//pw_chrono_mcu:pw_chrono_cooperative_system_timer' "${BRIDGE_BUILD}" \
  "Bridge does not consume the port's canonical cooperative timer target."
require_grep 'build:arduino_host --platforms=//:arduino_host_platform' "${ROOT_DIR}/.bazelrc" \
  "Arduino host config does not select its canonical Bazel platform."
forbid_grep "Arduino host backend flags are duplicated outside the platform definition." \
  -E '^build:arduino_host --@pigweed//pw_(log|chrono):' "${ROOT_DIR}/.bazelrc"
forbid_grep "obsolete AVR system timer target or header remains in Bridge." \
  -R -n -E 'pw_chrono_avr_system_timer|pw_chrono_avr/system_timer[.]h' \
  "${ROOT_DIR}/.bazelrc" "${ROOT_DIR}/BUILD.bazel" "${BRIDGE_BUILD}" "${ROOT_DIR}/mcubridge-library-arduino/src"

# ESP32-S3 toolchain isolation & bridge_lib hygiene.
forbid_grep "Xtensa toolchain must not be globally registered for AVR-only consumers." \
  -Fq 'register_toolchains("//:esp32s3_cc_toolchain_registration")' "${PORT_MODULE}"
[[ -f "${PORT_ROOT}/tools/bazel/esp32s3_toolchain/BUILD.bazel" ]] || \
  fail "ESP32-S3 toolchain is not isolated in its own Bazel package."
require_grep 'build:esp32s3_target --extra_toolchains=//tools/bazel/esp32s3_toolchain:esp32s3_cc_toolchain_registration' \
  "${PORT_ROOT}/.bazelrc" "ESP32-S3 toolchain is not selected only by its target config."

BRIDGE_LIB_BLOCK="$(sed -n '/name = "bridge_lib"/,/^)/p' "${BRIDGE_BUILD}")"
if grep -Fq '"tests/*.h"' <<<"${BRIDGE_LIB_BLOCK}"; then
  fail "production bridge_lib still exports host test headers."
fi
require_grep 'name = "bridge_test_support"' "${BRIDGE_BUILD}" \
  "host test headers are not isolated in bridge_test_support."
if grep -E 'pw_(checksum|polyfill|preprocessor|protobuf|varint)|pw_assert:check|pw_sync:' <<<"${BRIDGE_LIB_BLOCK}"; then
  fail "test-only or transitively supplied Pigweed dependencies remain direct bridge_lib deps."
fi

# ETL must not exist anywhere in production sources, port, or metadata.
ETL_CODE_RE='etl::|#include[[:space:]]*[<"]etl/|Embedded_Template_Library|ETL_NO_STL|ETL_FORCE_STD_INITIALIZER_LIST'
forbid_grep "ETL usage remains after the Pigweed migration." -R -n -E "${ETL_CODE_RE}" \
  "${ROOT_DIR}/mcubridge-library-arduino/src" \
  "${ROOT_DIR}/mcubridge-library-arduino/examples" \
  "${ROOT_DIR}/mcubridge-library-arduino/tests" \
  "${ROOT_DIR}/mcubridge-gateway-cpp/src" \
  "${ROOT_DIR}/mcubridge-gateway-cpp/tests" \
  "${ROOT_DIR}/tools/arduino_stub"
forbid_grep "ETL usage remains in the AVR Pigweed port." -R -n -E "${ETL_CODE_RE}" \
  --exclude-dir=.git --include='*.h' --include='*.hpp' --include='*.c' --include='*.cc' \
  --include='*.cpp' --include='*.cxx' --include='BUILD.bazel' --include='MODULE.bazel' \
  "${PORT_ROOT}"
forbid_grep "ETL remains in production dependency or build metadata." -n -E 'ETL|etl|Embedded_Template_Library|@etl' \
  "${ROOT_DIR}/MODULE.bazel" "${BRIDGE_BUILD}" "${ROOT_DIR}/mcubridge-library-arduino/library.properties" \
  "${ROOT_DIR}/tools/ci/run_clang_tidy.py" "${ROOT_DIR}/tools/protocol/templates/rpc_protocol.h.j2" \
  "${ROOT_DIR}/tools/arduino_stub/BUILD.bazel" "${ROOT_DIR}/requirements/runtime.toml" \
  "${ROOT_DIR}/tools/audit/sync_runtime_deps.py" "${ROOT_DIR}/.github/workflows/ci.yml" \
  "${ROOT_DIR}/.vscode/c_cpp_properties.json"

# Port-owned Arduino adapters & HAL consolidation.
PORT_STREAM_HEADER="${PORT_ROOT}/pw_stream_avr/public/pw_stream_avr/arduino_stream.h"
require_grep 'avr_port::ArduinoStream _arduino_stream;' "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.h" \
  "Bridge does not consume the port-owned Arduino Stream adapter."
require_grep 'class ArduinoStream final : public pw::stream::NonSeekableReaderWriter' "${PORT_STREAM_HEADER}" \
  "AVR port Arduino Stream adapter is missing."
forbid_grep "port-owned Arduino Stream adapter must remain Arduino API based, not MCU-specific." \
  -E 'ARDUINO_ARCH|ARDUINO_AVR|__AVR__' "${PORT_STREAM_HEADER}"
for port_target in \
  '"@avr_pigweed_port//pw_digital_io_avr:pw_digital_io_avr"' \
  '"@avr_pigweed_port//pw_analog_avr:pw_analog_avr"' \
  '"@avr_pigweed_port//pw_spi_avr:pw_spi_avr"' \
  '"@avr_pigweed_port//pw_stream_avr:pw_stream_avr"' \
  '"@avr_pigweed_port//pw_transfer_avr"'; do
  require_grep "${port_target}" "${BRIDGE_BUILD}" \
    "Bridge does not consume AVR port Arduino API target ${port_target}."
done
forbid_paths "duplicate Bridge-local Arduino Pigweed adapter remains" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/arduino_stream.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_io.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_io.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_spi.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_spi.cpp"
forbid_grep "unused Bridge-local atomic or memory-fence wrapper remains." \
  -R -n -E 'BRIDGE_ATOMIC_BLOCK|memory_fence' "${ROOT_DIR}/mcubridge-library-arduino/src"
forbid_grep "obsolete generated Pigweed repository or Bridge patch mirror remains." \
  -Eq 'pigweed_extension\.bzl|use_extension\([^)]*pigweed|pigweed_patches|tools/bazel/pigweed_patches' \
  "${MODULE}" "${PORT_MODULE}"
forbid_paths "redundant Bridge Pigweed patch directory remains" "${ROOT_DIR}/tools/bazel/pigweed_patches"
forbid_grep "legacy Pigweed checkout or generated transfer repository remains." \
  -R -n -E '@avr_pigweed_port_transfer|pw_transfer\.bzl|prepare_bridge_pigweed|third_party/pigweed' \
  "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/.github/workflows/ci.yml"
forbid_grep "architecture-specific implementation leaked into shared Bridge code." \
  -E 'ARDUINO_ARCH|ARDUINO_AVR|__AVR__|PigweedAVR' \
  "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/hal.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/hal.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/services/SPIService.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/services/SPIService.cpp"

forbid_paths "macro-driven ArchTraits header remains in the common HAL" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/ArchTraits.h"
require_grep '"src/hal/platform.cpp"' "${BRIDGE_BUILD}" \
  "Bazel does not compile the consolidated HAL platform source."
for platform_define in 'BRIDGE_PLATFORM_HOST=1' 'BRIDGE_PLATFORM_AVR=1' 'BRIDGE_PLATFORM_ESP32=1'; do
  require_grep "${platform_define}" "${BRIDGE_BUILD}" \
    "Bazel does not select HAL platform define ${platform_define}."
done
forbid_paths "duplicate HAL platform translation unit remains" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/backends/platform_host.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/backends/platform_avr.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/backends/platform_esp32.cpp"

# SAMD21 compile-only HAL provider & probe invariants.
require_grep '":samd21_target": ["@platforms//:incompatible"]' "${BRIDGE_BUILD}" \
  "SAMD21 production firmware must remain disabled pending full validation."
require_grep 'name = "samd21_hal_backend_compile"' "${BRIDGE_BUILD}" \
  "consolidated SAMD21 HAL compile probe is missing."
require_grep '"@pigweed//pw_toolchain/arm_clang:arm_clang_cc_toolchain_cortex-m0plus"' "${MODULE}" \
  "upstream Cortex-M0+ toolchain is not registered."
require_grep 'name = "samd21_pigweed_portable_probe"' "${ROOT_DIR}/tools/bazel/BUILD.bazel" \
  "SAMD21 portable Pigweed API probe is missing."
require_grep 'name = "samd21_boot_probe"' "${ROOT_DIR}/tools/bazel/BUILD.bazel" \
  "SAMD21 official startup/linker probe is missing."
require_grep 'bazel build --config=samd21' "${ROOT_DIR}/.github/workflows/ci.yml" \
  "CI does not build the SAMD21 validation targets."
forbid_grep "host emulation must not impersonate the SAMD architecture." \
  -Fq '"ARDUINO_ARCH_SAMD=1"' "${ROOT_DIR}/tools/arduino_stub/BUILD.bazel"
forbid_grep "legacy SAMD firmware/toolchain path remains enabled." \
  -n -E '@arduino:samd([/:]|$)|samd_toolchain_props|build_pigweed_archive_samd|PW_SAMD' \
  "${ROOT_DIR}/.github/workflows/ci.yml" "${ROOT_DIR}/mcubridge-library-arduino/firmware.bzl" "${BRIDGE_BUILD}"

awk '
  /bazel (build|cquery).*--config=samd21/ { in_samd = 1; cmd = "" }
  in_samd {
    cmd = cmd " " $0
    if (cmd ~ /(^|[[:space:]])\/\/mcubridge-library-arduino:bridge_lib([[:space:]]|$)/ ||
        cmd ~ /(^|[[:space:]])\/\/mcubridge-library-arduino:bridge_firmware[^[:space:]]*/) {
      print "ERROR: SAMD21 production Bridge target is enabled: " cmd > "/dev/stderr"
      exit 1
    }
    if ($0 !~ /\\[[:space:]]*$/) { in_samd = 0; cmd = "" }
  }
' "${ROOT_DIR}/.github/workflows/ci.yml" || exit 1
echo "PASS: Bridge resolves one pinned Pigweed source; SAMD21 uses the consolidated compile-only HAL provider."
