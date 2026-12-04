#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LIB_DIR="${ROOT_DIR}/mcubridge-library-arduino"
SRC_DIR="${LIB_DIR}/src"
STUB_DIR="${ROOT_DIR}/tools/arduino_stub/include"
METADATA_DIR="${ROOT_DIR}/build/clang-tidy"
ARDUINO_LIBS="${ARDUINO_LIB_DIR:-$HOME/Arduino/libraries}"

python3 "${ROOT_DIR}/tools/arduino_core_metadata.py" \
    --host-test \
    --write-header "${METADATA_DIR}/ArduinoCoreMetadata.h"

# Ensure Arduino libraries are present
if [ ! -f "$ARDUINO_LIBS/wolfssl/src/user_settings.h" ] || \
   [ ! -d "$ARDUINO_LIBS/PigweedAVR/src/pw_transfer" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_transfer/transfer_thread.h" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_log_avr/log_avr.h" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_assert_avr/assert_avr.h" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_log_backend/log_backend.h" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_chrono_cooperative/system_timer.h" ] || \
   [ ! -f "$ARDUINO_LIBS/PigweedAVR/src/pw_chrono_backend/system_timer_native.h" ] || \
   [ ! -f "$ARDUINO_LIBS/Nanopb/src/pb_common.h" ] || \
   [ ! -f "$ARDUINO_LIBS/Nanopb/src/pb_decode.h" ] || \
   [ ! -f "$ARDUINO_LIBS/Nanopb/src/pb_encode.h" ]; then
    mkdir -p "${ARDUINO_LIBS}"
    "${LIB_DIR}/tools/install.sh" "${ARDUINO_LIBS}"
fi

# shellcheck source=tools/ci/arduino_toolchains.sh
source "${ROOT_DIR}/tools/ci/arduino_toolchains.sh"

WOLFSSL_INC="$ARDUINO_LIBS/wolfssl/src"
stage_cooperative_pw_transfer "$METADATA_DIR/pw_transfer" "$ARDUINO_LIBS"

INCLUDES=(
    "-I${SRC_DIR}"
    "-I${SRC_DIR}/config"
    "-I${SRC_DIR}/protocol"
    "-I${ARDUINO_LIBS}/Nanopb/src"
    "-I${METADATA_DIR}"
    "-I${ROOT_DIR}/third_party/avr_pigweed_port/tools/bazel"
    "-I${STUB_DIR}"
    "-isystem${WOLFSSL_INC}"
    "-isystem${ARDUINO_LIBS}/wolfssl"
    "${PW_HOST_INC_FLAGS[@]}"
)

COMPILE_FLAGS=(
    "-std=c++17"
    "-DPROGMEM="
    "-DPB_PROTO_HEADER_VERSION=40"
    "-DWOLFSSL_USER_SETTINGS"
    "-DPW_RPC_USE_GLOBAL_MUTEX=0"
    "${PW_COOPERATIVE_DEFINES[@]}"
    "${INCLUDES[@]}"
)

echo "[clang-tidy] Auditing C++ sources with clang-tidy..."
# AVR-only translation units are validated by the AVR Bazel firmware build;
# host clang-tidy lacks the AVR compiler headers and target predefines.
SOURCES=($(find "${SRC_DIR}" -name "*.cpp" ! -name "pb_*.c" ! -name "*.pb.c" ! -name "platform_transfer_avr.cpp" ! -name "EepromTransfer.cpp") "${PW_PERIPHERAL_STAGED_SRCS[@]}")

for src in "${SOURCES[@]}"; do
    echo "[clang-tidy] Checking $(basename "$src")..."
    clang-tidy "$src" -- "${COMPILE_FLAGS[@]}"
done

echo "[clang-tidy] All C++ sources passed static analysis successfully."
