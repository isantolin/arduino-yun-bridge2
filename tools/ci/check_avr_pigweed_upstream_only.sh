#!/usr/bin/env bash
# Assert the Bridge uses one Pigweed source and preserves the port-owned patch set.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PORT_ROOT="${ROOT_DIR}/third_party/avr_pigweed_port"
MODULE="${ROOT_DIR}/MODULE.bazel"
PORT_MODULE="${PORT_ROOT}/MODULE.bazel"
PORT_PATCHES="${PORT_ROOT}/patches"
BRIDGE_BUILD="${ROOT_DIR}/mcubridge-library-arduino/BUILD.bazel"

[[ -f "${PORT_MODULE}" && -f "${PORT_PATCHES}/0000-avr-libstdcpp-headers.patch" &&
   -f "${PORT_PATCHES}/0001-avr-pw-transfer-and-protobuf.patch" &&
   -f "${PORT_PATCHES}/0002-avr-bzlmod-repository-mapping.patch" &&
   -f "${PORT_PATCHES}/0003b-avr-pw-transfer-bazel-targets.patch" &&
   -f "${PORT_PATCHES}/0003c-cooperative-transfer-registration.patch" &&
   -f "${PORT_PATCHES}/0004-avr-pw-string-vsnprintf.patch" ]] || {
  echo "ERROR: AVR port is missing one or more canonical Pigweed patches." >&2
  exit 1
}
grep -Fq 'bazel_dep(name = "pigweed", version = "0.0.1")' "${MODULE}"
grep -Fq 'remote = "https://pigweed.googlesource.com/pigweed/pigweed.git"' "${MODULE}"
grep -Fq 'commit = "247492d08e49dc912bc60e855b57c542a84257df"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0000-avr-libstdcpp-headers.patch"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0001-avr-pw-transfer-and-protobuf.patch"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0002-avr-bzlmod-repository-mapping.patch"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0003b-avr-pw-transfer-bazel-targets.patch"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0003c-cooperative-transfer-registration.patch"' "${MODULE}"
grep -Fq '"//third_party/avr_pigweed_port/patches:0004-avr-pw-string-vsnprintf.patch"' "${MODULE}"

# Bzlmod root overrides are intentionally declared by each standalone root:
# dependency-module overrides are ignored when the port is consumed by Bridge.
# Keep the port-owned patch manifest identical; Bridge owns no Pigweed patches.
extract_pigweed_patches() {
  local module_file="$1"
  awk '
    /git_override[(]/ { in_override = 1; is_pigweed = 0 }
    /module_name = "pigweed"/ && in_override { is_pigweed = 1 }
    /patches = [[]/ { if (is_pigweed) in_patches = 1; next }
    in_patches && /],/ { exit }
    in_patches && /[.]patch"/ {
      patch = $0
      sub(/^.*[/]/, "", patch)
      sub(/".*$/, "", patch)
      print patch
    }
    /^)/ && in_override { in_override = 0; is_pigweed = 0 }
  ' "${module_file}"
}
diff -u \
  <(extract_pigweed_patches "${PORT_MODULE}") \
  <(extract_pigweed_patches "${MODULE}") || {
  echo "ERROR: Bridge and AVR port apply different Pigweed patch manifests or ordering." >&2
  exit 1
}
# The Nanopb C runtime and Arduino library are one pinned upstream source
# owned by the AVR port. The Python generator stays on 0.4.9.1 because its
# generated protobuf code must match the Bridge's Protobuf 5.28.3 runtime.
PORT_NANOPB_REVISION="$(cat "${PORT_ROOT}/tools/ci/nanopb_revision.txt")"
for module_file in "${MODULE}" "${PORT_MODULE}"; do
  grep -Fq 'bazel_dep(name = "nanopb", version = "0.4.9")' "${module_file}" || {
    echo "ERROR: Nanopb Bzlmod dependency is missing from ${module_file}." >&2
    exit 1
  }
  grep -Fq "commit = \"${PORT_NANOPB_REVISION}\"" "${module_file}" || {
    echo "ERROR: Nanopb source pin differs from the AVR port revision in ${module_file}." >&2
    exit 1
  }
done
grep -Fq '"@nanopb//:nanopb"' "${BRIDGE_BUILD}" || {
  echo "ERROR: Bridge does not consume the canonical Nanopb runtime target." >&2
  exit 1
}
grep -Fq 'version=0.4.9.3' "${PORT_ROOT}/arduino/Nanopb/library.properties" || {
  echo "ERROR: exported Arduino Nanopb library is not aligned to 0.4.9.3." >&2
  exit 1
}
grep -Fq 'nanopb==0.4.9.1' "${ROOT_DIR}/requirements/runtime.toml" || {
  echo "ERROR: Nanopb Python generator pin is not compatible with the pinned Protobuf runtime." >&2
  exit 1
}
grep -Fq 'PB_CONVERT_DOUBLE_FLOAT 1' "${PORT_ROOT}/tools/export_arduino_library.py" || {
  echo "ERROR: AVR Nanopb double conversion is not owned by the port exporter." >&2
  exit 1
}
if grep -R -n -E 'nanopb_c|nanopb_core|NANOPB_CORE_FILES|NANOPB_VERSION|install_nanopb_core' \
  "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/mcubridge-library-arduino/tools/install.sh" \
  "${ROOT_DIR}/requirements/runtime.toml" "${ROOT_DIR}/tools/audit/sync_runtime_deps.py"; then
  echo "ERROR: a second Bridge-local Nanopb runtime remains." >&2
  exit 1
fi

# All modules in the shared graph must request the same rules_cc release.
PORT_STDLIB_MODULE="${PORT_ROOT}/tools/bazel/avr_libstdcpp_module/MODULE.bazel"
for module_file in "${MODULE}" "${PORT_MODULE}" "${PORT_STDLIB_MODULE}"; do
  grep -Fq 'bazel_dep(name = "rules_cc", version = "0.2.29")' "${module_file}" || {
    echo "ERROR: rules_cc version is not aligned at 0.2.29 in ${module_file}." >&2
    exit 1
  }
done

# Bridge and AVR port must consume one port-owned AVR libstdc++ module and
# compile the firmware with the same C++20 dialect. This is consolidation,
# not a ban on standard-library APIs.
PORT_STDLIB_ROOT="${PORT_ROOT}/tools/bazel/avr_libstdcpp_module"
for module_file in "${MODULE}" "${PORT_MODULE}"; do
  grep -Fq 'bazel_dep(name = "avr_libstdcpp", version = "0.1.0")' "${module_file}" || {
    echo "ERROR: AVR libstdc++ module version is not aligned in ${module_file}." >&2
    exit 1
  }
done
grep -Fq 'module_name = "avr_libstdcpp"' "${MODULE}" || {
  echo "ERROR: Bridge does not override AVR libstdc++ with the port-owned module." >&2
  exit 1
}
grep -Fq 'path = "third_party/avr_pigweed_port/tools/bazel/avr_libstdcpp_module"' "${MODULE}" || {
  echo "ERROR: Bridge resolves a second or non-canonical AVR libstdc++ module." >&2
  exit 1
}
grep -Fq 'remote = "https://github.com/modm-io/avr-libstdcpp.git"' "${PORT_STDLIB_ROOT}/MODULE.bazel" || {
  echo "ERROR: port-owned AVR libstdc++ source is not the canonical upstream repository." >&2
  exit 1
}
grep -Fq 'commit = "e4355030ec32212570ae1a3d21a267a2265fdd5e"' "${PORT_STDLIB_ROOT}/MODULE.bazel" || {
  echo "ERROR: AVR libstdc++ upstream source pin changed; review and align both roots." >&2
  exit 1
}
[[ "$(grep -Fc '"@avr_libstdcpp//:avr_libstdcpp"' "${BRIDGE_BUILD}")" -eq 1 ]] || {
  echo "ERROR: Bridge must declare the canonical AVR libstdc++ exactly once, on bridge_lib." >&2
  exit 1
}
grep -Fq '"@avr_libstdcpp//:avr_libstdcpp"' "${PORT_ROOT}/BUILD.bazel" || {
  echo "ERROR: AVR port firmware does not link the canonical AVR libstdc++ target." >&2
  exit 1
}
grep -Fq 'build:avr --cxxopt=-std=gnu++20' "${ROOT_DIR}/.bazelrc" || {
  echo "ERROR: Bridge AVR configuration is not aligned to the C++20 firmware dialect." >&2
  exit 1
}
grep -Fq 'build:avr_target --cxxopt=-std=gnu++20' "${PORT_ROOT}/.bazelrc" || {
  echo "ERROR: AVR port target configuration is not aligned to the C++20 firmware dialect." >&2
  exit 1
}

# The cooperative timer depends on the selected SystemClock facade, not a
# concrete AVR clock implementation. This allows the same timer backend to
# pair with the deterministic host clock in Bridge tests.
PORT_CHRONO_BUILD="${PORT_ROOT}/pw_chrono_mcu/BUILD.bazel"
TOOLCHAIN_SCRIPT="${ROOT_DIR}/tools/ci/arduino_toolchains.sh"
PORT_CLOCK_CONFIG="${PORT_ROOT}/pw_chrono_mcu/public_overrides/pw_chrono_backend/system_clock_config.h"
[[ -f "${PORT_CLOCK_CONFIG}" ]] || {
  echo "ERROR: shared MCU SystemClock configuration is missing from the AVR port." >&2
  exit 1
}
[[ ! -e "${PORT_ROOT}/pw_chrono_avr/public_overrides/pw_chrono_backend/system_clock_config.h" &&
   ! -e "${ROOT_DIR}/tools/pw_chrono_arduino" ]] || {
  echo "ERROR: duplicate AVR/Bridge SystemClock configuration remains outside pw_chrono_mcu." >&2
  exit 1
}
grep -Fq '@avr_pigweed_port//pw_chrono_mcu:pw_chrono_mcu_system_clock_arduino' "${ROOT_DIR}/BUILD.bazel" || {
  echo "ERROR: Bridge does not consume the port-owned Arduino SystemClock backend." >&2
  exit 1
}
grep -Fq 'pw_chrono_mcu/public_overrides"' "${TOOLCHAIN_SCRIPT}" || {
  echo "ERROR: Arduino toolchain does not include the canonical MCU clock configuration." >&2
  exit 1
}
if grep -E 'pw_chrono_avr/public|tools/pw_chrono_arduino' "${TOOLCHAIN_SCRIPT}"; then
  echo "ERROR: Arduino toolchain still references a duplicate SystemClock configuration." >&2
  exit 1
fi
if grep -A8 -F 'name = "pw_chrono_cooperative_system_timer"' "${PORT_CHRONO_BUILD}" | grep -Fq '//pw_chrono_avr:pw_chrono_avr_system_clock'; then
  echo "ERROR: cooperative timer is coupled to a concrete AVR clock backend." >&2
  exit 1
fi
grep -Fq 'pw_chrono_mcu/src/system_timer.cpp' "${TOOLCHAIN_SCRIPT}" || {
  echo "ERROR: Arduino toolchain does not compile the port-owned cooperative timer source." >&2
  exit 1
}
if grep -Fq 'pw_chrono_avr/src/system_timer.cpp' "${TOOLCHAIN_SCRIPT}"; then
  echo "ERROR: Arduino toolchain still references the obsolete AVR timer source path." >&2
  exit 1
fi
grep -Fq 'pw_chrono_mcu/public_overrides_timer' "${TOOLCHAIN_SCRIPT}" || {
  echo "ERROR: Arduino toolchain omits the cooperative timer backend include tree." >&2
  exit 1
}

grep -Fq '@avr_pigweed_port//pw_chrono_mcu:pw_chrono_cooperative_system_timer' "${BRIDGE_BUILD}" || {
  echo "ERROR: Bridge does not consume the port's canonical cooperative timer target." >&2
  exit 1
}
grep -Fq 'build:arduino_host --platforms=//:arduino_host_platform' "${ROOT_DIR}/.bazelrc" || {
  echo "ERROR: Arduino host config does not select its canonical Bazel platform." >&2
  exit 1
}
if grep -E '^build:arduino_host --@pigweed//pw_(log|chrono):' "${ROOT_DIR}/.bazelrc"; then
  echo "ERROR: Arduino host backend flags are duplicated outside the platform definition." >&2
  exit 1
fi
if grep -R -n -E 'pw_chrono_avr_system_timer|pw_chrono_avr/system_timer[.]h' \
  "${ROOT_DIR}/.bazelrc" "${ROOT_DIR}/BUILD.bazel" "${BRIDGE_BUILD}" \
  "${ROOT_DIR}/mcubridge-library-arduino/src"; then
  echo "ERROR: obsolete AVR system timer target or header remains in Bridge." >&2
  exit 1
fi

if grep -Fq 'register_toolchains("//:esp32s3_cc_toolchain_registration")' "${PORT_MODULE}"; then
  echo "ERROR: Xtensa toolchain must not be globally registered for AVR-only consumers." >&2
  exit 1
fi
[[ -f "${PORT_ROOT}/tools/bazel/esp32s3_toolchain/BUILD.bazel" ]] || {
  echo "ERROR: ESP32-S3 toolchain is not isolated in its own Bazel package." >&2
  exit 1
}
grep -Fq 'build:esp32s3_target --extra_toolchains=//tools/bazel/esp32s3_toolchain:esp32s3_cc_toolchain_registration' "${PORT_ROOT}/.bazelrc" || {
  echo "ERROR: ESP32-S3 toolchain is not selected only by its target config." >&2
  exit 1
}
# Keep host-only test headers and their helpers out of the production library.
BRIDGE_LIB_BLOCK="$(sed -n '/name = "bridge_lib"/,/^)/p' "${BRIDGE_BUILD}")"
if grep -Fq '"tests/*.h"' <<<"${BRIDGE_LIB_BLOCK}"; then
  echo "ERROR: production bridge_lib still exports host test headers." >&2
  exit 1
fi
grep -Fq 'name = "bridge_test_support"' "${BRIDGE_BUILD}" || {
  echo "ERROR: host test headers are not isolated in bridge_test_support." >&2
  exit 1
}
if grep -E 'pw_(checksum|polyfill|preprocessor|protobuf|varint)|pw_assert:check|pw_sync:' <<<"${BRIDGE_LIB_BLOCK}"; then
  echo "ERROR: test-only or transitively supplied Pigweed dependencies remain direct bridge_lib deps." >&2
  exit 1
fi

# ETL is no longer a firmware, example, test, or host-emulation dependency.
if grep -R -n -E 'etl::|#include[[:space:]]*[<"]etl/|Embedded_Template_Library|ETL_NO_STL|ETL_FORCE_STD_INITIALIZER_LIST' \
    "${ROOT_DIR}/mcubridge-library-arduino/src" \
    "${ROOT_DIR}/mcubridge-library-arduino/examples" \
    "${ROOT_DIR}/mcubridge-library-arduino/tests" \
    "${ROOT_DIR}/mcubridge-gateway-cpp/src" \
    "${ROOT_DIR}/mcubridge-gateway-cpp/tests" \
    "${ROOT_DIR}/tools/arduino_stub"; then
  echo "ERROR: ETL usage remains after the Pigweed migration." >&2
  exit 1
fi
# The standalone AVR port is also a production dependency. Scan its C/C++
# sources, Bazel packages, and module metadata so ETL cannot re-enter through
# a port-owned adapter or target dependency.
if grep -R -n -E 'etl::|#include[[:space:]]*[<"]etl/|Embedded_Template_Library|ETL_NO_STL|ETL_FORCE_STD_INITIALIZER_LIST' \
    --exclude-dir=.git \
    --include='*.h' --include='*.hpp' --include='*.c' --include='*.cc' \
    --include='*.cpp' --include='*.cxx' --include='BUILD.bazel' \
    --include='MODULE.bazel' "${PORT_ROOT}"; then
  echo "ERROR: ETL usage remains in the AVR Pigweed port." >&2
  exit 1
fi
if grep -n -E 'ETL|etl|Embedded_Template_Library|@etl' \
    "${ROOT_DIR}/MODULE.bazel" \
    "${ROOT_DIR}/mcubridge-library-arduino/BUILD.bazel" \
    "${ROOT_DIR}/mcubridge-library-arduino/library.properties" \
    "${ROOT_DIR}/tools/ci/compile_firmware.sh" \
    "${ROOT_DIR}/tools/ci/arduino_toolchains.sh" \
    "${ROOT_DIR}/tools/ci/run_clang_tidy.sh" \
    "${ROOT_DIR}/mcubridge-library-arduino/tools/install.sh" \
    "${ROOT_DIR}/tools/protocol/templates/rpc_protocol.h.j2" \
    "${ROOT_DIR}/tools/arduino_stub/BUILD.bazel" \
    "${ROOT_DIR}/requirements/runtime.toml" \
    "${ROOT_DIR}/tools/audit/sync_runtime_deps.py" \
    "${ROOT_DIR}/.github/workflows/ci.yml" \
    "${ROOT_DIR}/.vscode/c_cpp_properties.json"; then
  echo "ERROR: ETL remains in production dependency or build metadata." >&2
  exit 1
fi

# Arduino GPIO/ADC/SPI/Stream adapters are owned by the AVR port. Bridge
# consumes those targets directly; do not keep duplicate local implementations.
grep -Fq 'avr_port::ArduinoStream _arduino_stream;' "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.h" || {
  echo "ERROR: Bridge does not consume the port-owned Arduino Stream adapter." >&2
  exit 1
}
PORT_STREAM_HEADER="${PORT_ROOT}/pw_stream_avr/public/pw_stream_avr/arduino_stream.h"
grep -Fq 'class ArduinoStream final : public pw::stream::NonSeekableReaderWriter' "${PORT_STREAM_HEADER}" || {
  echo "ERROR: AVR port Arduino Stream adapter is missing." >&2
  exit 1
}
if grep -E 'ARDUINO_ARCH|ARDUINO_AVR|__AVR__' "${PORT_STREAM_HEADER}"; then
  echo "ERROR: port-owned Arduino Stream adapter must remain Arduino API based, not MCU-specific." >&2
  exit 1
fi
for port_target in \
  '"@avr_pigweed_port//pw_digital_io_avr:pw_digital_io_avr"' \
  '"@avr_pigweed_port//pw_analog_avr:pw_analog_avr"' \
  '"@avr_pigweed_port//pw_spi_avr:pw_spi_avr"' \
  '"@avr_pigweed_port//pw_stream_avr:pw_stream_avr"'; do
  grep -Fq "${port_target}" "${BRIDGE_BUILD}" || {
    echo "ERROR: Bridge does not consume AVR port Arduino API target ${port_target}." >&2
    exit 1
  }
done
for duplicate in \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/arduino_stream.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_io.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_io.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_spi.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/pigweed_arduino_spi.cpp"; do
  [[ ! -e "${duplicate}" ]] || {
    echo "ERROR: duplicate Bridge-local Arduino Pigweed adapter remains: ${duplicate}" >&2
    exit 1
  }
done
grep -Fq '"@pigweed//pw_transfer:pw_transfer_avr"' "${BRIDGE_BUILD}" || {
  echo "ERROR: Bridge does not consume canonical upstream pw_transfer target." >&2
  exit 1
}
if grep -R -n -E 'BRIDGE_ATOMIC_BLOCK|memory_fence' "${ROOT_DIR}/mcubridge-library-arduino/src"; then
  echo "ERROR: unused Bridge-local atomic or memory-fence wrapper remains." >&2
  exit 1
fi
if grep -Eq 'pigweed_extension\.bzl|use_extension\([^)]*pigweed|pigweed_patches|tools/bazel/pigweed_patches' "${MODULE}" "${PORT_MODULE}"; then
  echo "ERROR: obsolete generated Pigweed repository or Bridge patch mirror remains." >&2
  exit 1
fi
if [[ -d "${ROOT_DIR}/tools/bazel/pigweed_patches" ]]; then
  echo "ERROR: redundant Bridge Pigweed patch directory remains." >&2
  exit 1
fi
if grep -R -n -E '@avr_pigweed_port_transfer|pw_transfer\.bzl|prepare_bridge_pigweed|third_party/pigweed' "${MODULE}" "${BRIDGE_BUILD}" "${ROOT_DIR}/.github/workflows/ci.yml" "${ROOT_DIR}/tools/ci/arduino_toolchains.sh"; then
  echo "ERROR: legacy Pigweed checkout or generated transfer repository remains." >&2
  exit 1
fi
# Bridge-facing APIs and services are architecture-neutral. Platform selection
# belongs to Bazel; MCU-specific implementations live in backend source files.
for shared_file in \
  "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/Bridge.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/hal.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/hal/hal.cpp" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/services/SPIService.h" \
  "${ROOT_DIR}/mcubridge-library-arduino/src/services/SPIService.cpp"; do
  if grep -E 'ARDUINO_ARCH|ARDUINO_AVR|__AVR__|PigweedAVR' "${shared_file}"; then
    echo "ERROR: architecture-specific implementation leaked into shared Bridge code: ${shared_file}" >&2
    exit 1
  fi
done
# Platform-specific HAL primitives are selected by Bazel; common HAL code is architecture-neutral.
[[ ! -e "${ROOT_DIR}/mcubridge-library-arduino/src/hal/ArchTraits.h" ]] || {
  echo "ERROR: macro-driven ArchTraits header remains in the common HAL." >&2
  exit 1
}
for platform_source in \
  "src/hal/backends/platform_host.cpp" \
  "src/hal/backends/platform_avr.cpp" \
  "src/hal/backends/platform_esp32.cpp"; do
  grep -Fq "${platform_source}" "${BRIDGE_BUILD}" || {
    echo "ERROR: Bazel does not select the HAL platform source ${platform_source}." >&2
    exit 1
  }
done
# SAMD21 remains an ARM toolchain platform only; no Bridge firmware backend
# or Arduino SAMD build is claimed until Pigweed upstream provides the APIs.
grep -Fq 'target_compatible_with = select({' "${BRIDGE_BUILD}" || {
  echo "ERROR: SAMD21 Bridge firmware target is not explicitly marked unsupported." >&2
  exit 1
}
grep -Fq '":samd21_target": ["@platforms//:incompatible"]' "${BRIDGE_BUILD}" || {
  echo "ERROR: SAMD21 Bridge firmware must remain incompatible until upstream support exists." >&2
  exit 1
}
if grep -E 'tools/bazel/samd21|pw_transfer_cooperative|arduino_stub_samd|ARDUINO_ARCH_SAMD=1' "${BRIDGE_BUILD}"; then
  echo "ERROR: local SAMD backend or Arduino architecture define remains in the Bridge Bazel graph." >&2
  exit 1
fi
[[ ! -d "${ROOT_DIR}/tools/bazel/samd21" && ! -d "${ROOT_DIR}/mcubridge-library-arduino/src/hal/backends/samd" ]] || {
  echo "ERROR: local SAMD backend package must not exist." >&2
  exit 1
}
grep -Fq '"@pigweed//pw_toolchain/arm_clang:arm_clang_cc_toolchain_cortex-m0plus"' "${MODULE}" || {
  echo "ERROR: upstream Cortex-M0+ toolchain is not registered." >&2
  exit 1
}
grep -Fq 'build:samd21 --platforms=//platforms:samd21' "${ROOT_DIR}/.bazelrc" || {
  echo "ERROR: SAMD21 Bazel config does not select its ARM platform." >&2
  exit 1
}
if grep -E '^build:samd21 .*(@pigweed//pw_(chrono|sys_io):.*backend|tools/bazel/samd21|@avr_pigweed_port)' "${ROOT_DIR}/.bazelrc"; then
  echo "ERROR: SAMD21 Bazel config still selects a local hardware backend." >&2
  exit 1
fi
grep -Fq '":samd21_mcu"' "${ROOT_DIR}/platforms/BUILD.bazel" || {
  echo "ERROR: SAMD21 platform is not uniquely identified apart from generic Cortex-M0+." >&2
  exit 1
}
for upstream_exception_target in \
  '"@pigweed//pw_cpu_exception:basic_handler"' \
  '"@pigweed//pw_cpu_exception_cortex_m:cpu_exception"' \
  '"@pigweed//pw_cpu_exception_cortex_m:cpu_exception_impl"' \
  '"@pigweed//pw_cpu_exception_cortex_m:support"' \
  '"@pigweed//pw_cpu_exception_cortex_m:cpu_state"' \
  '"@pigweed//pw_cpu_exception_cortex_m:util"'; do
  grep -Fq "${upstream_exception_target}" "${ROOT_DIR}/tools/bazel/BUILD.bazel" || {
    echo "ERROR: SAMD21 probe omits upstream Cortex-M exception target ${upstream_exception_target}." >&2
    exit 1
  }
done
for upstream_exception_flag in \
  '--@pigweed//pw_cpu_exception:entry_backend=@pigweed//pw_cpu_exception_cortex_m:cpu_exception' \
  '--@pigweed//pw_cpu_exception:entry_backend_impl=@pigweed//pw_cpu_exception_cortex_m:cpu_exception_impl' \
  '--@pigweed//pw_cpu_exception:handler_backend=@pigweed//pw_cpu_exception:basic_handler' \
  '--@pigweed//pw_cpu_exception:support_backend=@pigweed//pw_cpu_exception_cortex_m:support'; do
  grep -Fq -- "${upstream_exception_flag}" "${ROOT_DIR}/platforms/BUILD.bazel" || {
    echo "ERROR: SAMD21 platform does not select upstream Cortex-M exception facade ${upstream_exception_flag}." >&2
    exit 1
  }
done
grep -Fq '"@pigweed//pw_cpu_exception_cortex_m:cpu_state"' "${ROOT_DIR}/tools/bazel/BUILD.bazel" || {
  echo "ERROR: SAMD21 compile probe omits upstream Cortex-M CPU state support." >&2
  exit 1
}
grep -Fq '"@pigweed//pw_cpu_exception_cortex_m:util"' "${ROOT_DIR}/tools/bazel/BUILD.bazel" || {
  echo "ERROR: SAMD21 compile probe omits upstream Cortex-M exception utilities." >&2
  exit 1
}
grep -Fq 'name = "samd21_pigweed_portable_probe"' "${ROOT_DIR}/tools/bazel/BUILD.bazel" || {
  echo "ERROR: SAMD21 Pigweed portable probe target is missing." >&2
  exit 1
}
grep -Fq 'target_compatible_with = ["//platforms:samd21_mcu"]' "${ROOT_DIR}/tools/bazel/BUILD.bazel" || {
  echo "ERROR: Pigweed portable compile probe is not scoped to SAMD21." >&2
  exit 1
}
grep -Fq 'bazel build --config=samd21 //tools/bazel:samd21_pigweed_portable_probe' "${ROOT_DIR}/.github/workflows/ci.yml" || {
  echo "ERROR: CI does not compile the upstream Pigweed portable APIs for SAMD21." >&2
  exit 1
}
if grep -Fq '"ARDUINO_ARCH_SAMD=1"' "${ROOT_DIR}/tools/arduino_stub/BUILD.bazel"; then
  echo "ERROR: host emulation must not impersonate the SAMD architecture." >&2
  exit 1
fi
[[ ! -e "${ROOT_DIR}/tools/arduino_stub/include/FlashStorage.h" ]] || {
  echo "ERROR: obsolete SAMD FlashStorage stub remains." >&2
  exit 1
}
if grep -n -E 'arduino:samd|samd_toolchain_props|build_pigweed_archive_samd|PW_SAMD|bazel build --config=samd21.*bridge_lib|bazel cquery --config=samd21.*bridge_lib' \
  "${TOOLCHAIN_SCRIPT}" "${ROOT_DIR}/tools/ci/compile_firmware.sh" "${ROOT_DIR}/tools/ci/ci_arduino.sh" "${ROOT_DIR}/.github/workflows/ci.yml"; then
  echo "ERROR: active Arduino SAMD firmware build path remains." >&2
  exit 1
fi
echo "PASS: Bridge resolves one pinned Pigweed source; SAMD21 remains ARM-toolchain-only without local backends."
