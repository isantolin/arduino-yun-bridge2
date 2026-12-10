#!/bin/bash
# NOTE: set -e is intentionally omitted; parallel background jobs + wait
# require manual exit-code handling. pipefail is still active.
set -o pipefail

# Ensure we are in the repo root
cd "$(dirname "$0")/../.."

# shellcheck source=tools/ci/arduino_toolchains.sh
source "$PWD/tools/ci/arduino_toolchains.sh"

echo "Initializing Arduino CI environment..."
ensure_arduino_cli

# Get standard library path
USER_LIB_DIR="$HOME/Arduino/libraries"
if [ ! -d "$USER_LIB_DIR" ]; then
    # Try alternate path for some linux distros/actions
    USER_LIB_DIR="$HOME/Documents/Arduino/libraries"
fi

# Update core index and install cores only if not already installed by CI workflow
if [ ! -d "$HOME/.arduino15/packages/arduino/hardware/avr" ] || \
   [ ! -d "$HOME/.arduino15/packages/esp32/hardware/esp32" ]; then
    echo "Updating core index..."
    if ! arduino-cli core update-index; then
        echo "[WARN] arduino-cli core update-index failed; bootstrapping package_index.tar.bz2 directly..."
        mkdir -p "$HOME/.arduino15"
        curl -fsSL "https://downloads.arduino.cc/packages/package_index.tar.bz2" | tar -xjf - -C "$HOME/.arduino15"
    fi

    echo "Installing Arduino AVR and the Espressif ESP32 core..."
    arduino-cli core install arduino:avr || {
        echo "Failed to install required Arduino board cores" >&2
        exit 1
    }
    bash "$PWD/tools/ci/install_espressif_core.sh"
fi

# Install official dependencies if missing
if [ ! -d "$USER_LIB_DIR/WiFiNINA" ]; then
    echo "Installing official libraries..."
    arduino-cli lib install WiFiNINA || { echo "Failed to install WiFiNINA"; exit 1; }
fi

# Reuse protocol outputs only when the complete Bazel-generated artifact set
# is present. A single surviving header must not mask a partial generation.
PROTOCOL_REQUIRED_FILES=(
    "./mcubridge-library-arduino/src/protocol/rpc_protocol.h"
    "./mcubridge-library-arduino/src/protocol/rpc_hw_config.h"
    "./mcubridge-library-arduino/src/protocol/config_schema.pb.h"
    "./mcubridge-library-arduino/src/protocol/config_schema.pb.c"
    "./mcubridge-library-arduino/src/protocol/mcu_wire.pb.h"
    "./mcubridge-library-arduino/src/protocol/mcu_wire.pb.c"
    "./mcubridge-library-arduino/src/protocol/mcu_wire.rpc.pb.h"
    "./mcubridge/mcubridge/protocol/protocol.py"
    "./mcubridge/mcubridge/protocol/config_schema_pb2.py"
    "./mcubridge/mcubridge/protocol/config_schema_pb2.pyi"
    "./mcubridge/mcubridge/protocol/mcu_wire_pb2.py"
    "./mcubridge/mcubridge/protocol/mcu_wire_pb2.pyi"
    "./mcubridge/mcubridge/protocol/cloud_gateway_pb2.py"
    "./mcubridge/mcubridge/protocol/cloud_gateway_pb2.pyi"
    "./mcubridge/mcubridge/protocol/gateway/gateway_control_pb2.py"
    "./mcubridge/mcubridge/protocol/gateway/gateway_control_pb2.pyi"
    "./mcubridge/mcubridge/protocol/gateway/__init__.py"
    "./mcubridge-client-examples/mcubridge_client/protocol.py"
    "./mcubridge-client-examples/mcubridge_client/config_schema_pb2.py"
    "./mcubridge-client-examples/mcubridge_client/config_schema_pb2.pyi"
    "./mcubridge-client-examples/mcubridge_client/mcu_wire_pb2.py"
    "./mcubridge-client-examples/mcubridge_client/mcu_wire_pb2.pyi"
    "./mcubridge-client-examples/mcubridge_client/cloud_gateway_pb2.py"
    "./mcubridge-client-examples/mcubridge_client/cloud_gateway_pb2.pyi"
    "./mcubridge-client-examples/mcubridge_client/gateway/gateway_control_pb2.py"
    "./mcubridge-client-examples/mcubridge_client/gateway/gateway_control_pb2.pyi"
    "./mcubridge-client-examples/mcubridge_client/gateway/__init__.py"
)
PROTOCOL_GENERATION_REQUIRED=0
for required_file in "${PROTOCOL_REQUIRED_FILES[@]}"; do
    if [ ! -f "$required_file" ]; then
        echo "[ci_arduino] Missing generated protocol artifact: $required_file"
        PROTOCOL_GENERATION_REQUIRED=1
    fi
done
if [ "$PROTOCOL_GENERATION_REQUIRED" -eq 1 ]; then
    echo "Generating canonical Bazel protocol bindings..."
    generate_protocol_bindings
fi

# Always refresh the generated Arduino exports from the AVR port's Bazel targets.
# The export includes upstream Pigweed RPC and cooperative pw_transfer bindings;
# Bridge protocol generation must not invoke a second, manual protoc pipeline.
echo "[ci_arduino] Refreshing Arduino libraries from the pinned source tree..."
./mcubridge-library-arduino/tools/install.sh "$USER_LIB_DIR"

# Fail at the export boundary instead of producing confusing sketch-level
# include errors when an incomplete/cached library was selected.
# (Cooperative pw_transfer and pw_log headers are verified below by
# stage_cooperative_pw_transfer in tools/ci/arduino_toolchains.sh.)
for required_header in \
    "$USER_LIB_DIR/Nanopb/src/pb.h" \
    "$USER_LIB_DIR/PigweedAVR/src/PigweedAVR.h" \
    "$USER_LIB_DIR/McuBridge/src/Bridge.h" \
    "$USER_LIB_DIR/McuBridge/src/protocol/mcu_wire.pb.h"; do
    if [ ! -f "$required_header" ]; then
        echo "[ci_arduino] ERROR: incomplete generated Arduino library; missing $required_header" >&2
        exit 1
    fi
done

# Define library path (current repo's library folder)
LIB_PATH="$PWD/mcubridge-library-arduino"

# Define memory-capable, library-supported target boards (SSOT: tools.boards).
if command -v python3 >/dev/null 2>&1 && python3 -c "import tools.boards" >/dev/null 2>&1; then
    TARGET_BOARDS=($(python3 -m tools.boards fqbns))
else
    TARGET_BOARDS=("arduino:avr:mega" "esp32:esp32:nano_nora")
fi
EXAMPLES_DIR="$LIB_PATH/examples"
BUILD_OUTPUT_DIR="${1:-}"

# Convert to absolute path if not empty
if [ -n "$BUILD_OUTPUT_DIR" ]; then
    mkdir -p "$BUILD_OUTPUT_DIR"
    BUILD_OUTPUT_DIR=$(cd "$BUILD_OUTPUT_DIR" && pwd)
fi

# Only shift if an argument was provided
if [ "$#" -gt 0 ]; then
    shift
fi

# All remaining arguments are treated as extra build properties
EXTRA_PROPS=()
while [ "$#" -gt 0 ]; do
    EXTRA_PROPS+=("--build-property" "$1")
    shift
done

# Maximum parallel compilation jobs
MAX_JOBS=${MAX_JOBS:-4}

# Temp dir for build logs
_LOG_DIR=$(mktemp -d)
trap 'chmod -R u+w "$_LOG_DIR" 2>/dev/null || true; rm -rf "$_LOG_DIR"' EXIT

# Stage cooperative pw_transfer for the ESP32-S3 worker using the exact
# cooperative headers/sources exported
# by install.sh without sharing AVR-only headers from PigweedAVR/src.
stage_cooperative_pw_transfer "${_LOG_DIR}/pw_transfer" "$USER_LIB_DIR" || exit 1

# Compile a single sketch for a given board.
# Runs sequentially per board inside compile_board() so it can reuse the
# per-board compiled core.a and libraries (MbedTLS, wolfssl, PigweedAVR, McuBridge).
compile_sketch() {
    local FQBN="$1"
    local sketch="$2"
    local sketch_dir sketch_name BOARD_NAME LOG_FILE BOARD_WORK_DIR

    sketch_dir=$(cd "$(dirname "$sketch")" && pwd)
    sketch_name=$(basename "$sketch_dir")
    sketch="$sketch_dir/$(basename "$sketch")"
    BOARD_NAME="${FQBN//:/-}"
    LOG_FILE="${_LOG_DIR}/${BOARD_NAME}__${sketch_name}.log"
    BOARD_WORK_DIR="${_LOG_DIR}/build/${BOARD_NAME}"
    mkdir -p "$BOARD_WORK_DIR"

    local COMMON_FLAGS="$PW_COMMON_MCU_FLAGS"
    local LINK_FLAGS=()
    local AVR_PROPS=()
    local AVR_STDCPP_INC=""
    local ARCH_INC=""
    if [[ "$FQBN" == esp32:esp32:* ]]; then
        local PW_LIB_ARCHIVE_ESP32="${_LOG_DIR}/libpigweed_esp32.a"
        if [ ! -f "$PW_LIB_ARCHIVE_ESP32" ]; then
            build_pigweed_archive_esp32 "$PW_LIB_ARCHIVE_ESP32" "${LIB_PATH}/src" "$USER_LIB_DIR" || return 1
        fi
        LINK_FLAGS=(
            "--build-property" "compiler.c.elf.extra_flags=-Wl,--whole-archive,${PW_LIB_ARCHIVE_ESP32},--no-whole-archive -Wl,-T,${PW_TOKENIZER_CUSTOM_LD}"
        )
        COMMON_FLAGS+=" $PW_COOPERATIVE_DEFS"
        ARCH_INC="$PW_ESP32_INC"
    elif [[ "$FQBN" == arduino:avr:* ]]; then
        local PW_LIB_ARCHIVE_AVR="${_LOG_DIR}/libpigweed_avr.a"
        if [ ! -f "$PW_LIB_ARCHIVE_AVR" ]; then
            build_pigweed_archive_avr "$PW_LIB_ARCHIVE_AVR" "${LIB_PATH}/src" "$USER_LIB_DIR" || return 1
        fi
        COMMON_FLAGS+=" -flto -Wno-lto-type-mismatch -D__cpp_lib_endian=201907L"
        avr_toolchain_props "$USER_LIB_DIR"
        LINK_FLAGS=(
            "--build-property" "compiler.c.elf.extra_flags=-flto -fno-strict-aliasing -Wno-lto-type-mismatch -Wl,--whole-archive,${PW_LIB_ARCHIVE_AVR},--no-whole-archive -Wl,-T,${PW_TOKENIZER_DEFAULT_LD}"
            "--build-property" "compiler.cpp.elf.extra_flags=-flto -fno-strict-aliasing -Wno-lto-type-mismatch -Wl,--whole-archive,${PW_LIB_ARCHIVE_AVR},--no-whole-archive -Wl,-T,${PW_TOKENIZER_DEFAULT_LD}"
            "--build-property" "compiler.elf.extra_flags=-flto -fno-strict-aliasing -Wno-lto-type-mismatch -Wl,--whole-archive,${PW_LIB_ARCHIVE_AVR},--no-whole-archive -Wl,-T,${PW_TOKENIZER_DEFAULT_LD}"
        )
        ARCH_INC="$AVR_STDCPP_INC $PW_AVR_INC"
    fi
    local BUILD_FLAGS=(
        "--fqbn" "$FQBN"
        "--library" "$LIB_PATH"
        "--libraries" "$USER_LIB_DIR"
        "--warnings" "default"
        "${AVR_PROPS[@]}"
        "--build-property" "compiler.cpp.extra_flags=-std=gnu++20 -fno-exceptions $COMMON_FLAGS $ARCH_INC"
        "--build-property" "compiler.c.extra_flags=-std=gnu11 $COMMON_FLAGS $ARCH_INC"
    )
    BUILD_FLAGS+=("${LINK_FLAGS[@]}")
    BUILD_FLAGS+=("${EXTRA_PROPS[@]}")
    BUILD_FLAGS+=("--build-path" "$BOARD_WORK_DIR")

    local BOARD_CACHE_DIR="${_LOG_DIR}/cache/${BOARD_NAME}"
    mkdir -p "$BOARD_CACHE_DIR"
    BUILD_FLAGS+=("--build-cache-path" "$BOARD_CACHE_DIR")

    if [ -f "$BOARD_WORK_DIR/build.options.json" ]; then
        python3 -c '
import json, os, sys
opts_path, sketch_file, sketch_dir = sys.argv[1], sys.argv[2], sys.argv[3]
with open(opts_path, "r", encoding="utf-8") as f:
    data = json.load(f)
loc = data.get("sketchLocation", "")
data["sketchLocation"] = sketch_file if loc.endswith(".ino") else sketch_dir
with open(opts_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
' "$BOARD_WORK_DIR/build.options.json" "$sketch" "$sketch_dir"
        rm -rf "$BOARD_WORK_DIR/sketch" "$BOARD_WORK_DIR"/*.elf "$BOARD_WORK_DIR"/*.bin "$BOARD_WORK_DIR"/*.hex "$BOARD_WORK_DIR"/*.eep "$BOARD_WORK_DIR"/*.map
    fi

    if LC_ALL=C LANG=C arduino-cli compile "${BUILD_FLAGS[@]}" "$sketch" > "$LOG_FILE" 2>&1; then
        echo "✓ $sketch_name ($FQBN)"
        if [ -n "$BUILD_OUTPUT_DIR" ]; then
            local SKETCH_BUILD_DIR="$BUILD_OUTPUT_DIR/${BOARD_NAME}/$sketch_name"
            mkdir -p "$SKETCH_BUILD_DIR"
            cp -f "$BOARD_WORK_DIR/${sketch_name}.ino.elf" "$SKETCH_BUILD_DIR/" 2>/dev/null || \
                cp -f "$BOARD_WORK_DIR"/*.elf "$SKETCH_BUILD_DIR/" 2>/dev/null || true
        fi
        if [ -n "${ARDUINO_METRICS_DIR:-}" ]; then
            mkdir -p "$ARDUINO_METRICS_DIR"
            cp "$LOG_FILE" "$ARDUINO_METRICS_DIR/${BOARD_NAME}__${sketch_name}.log"
        fi
        return 0
    else
        if [ -n "${ARDUINO_METRICS_DIR:-}" ]; then
            mkdir -p "$ARDUINO_METRICS_DIR"
            cp "$LOG_FILE" "$ARDUINO_METRICS_DIR/${BOARD_NAME}__${sketch_name}.log"
        fi
        echo "✗ $sketch_name failed for $FQBN!"
        cat "$LOG_FILE" >&2
        return 1
    fi
}

# Collect all sketches, then compile each board in its own parallel worker
# so sketches for the same board reuse BOARD_WORK_DIR sequentially without core.a races.
echo "Compiling examples in parallel across ${#TARGET_BOARDS[@]} target boards..."
pids=()
CRITICAL_FAIL=0

SKETCHES=()
while IFS= read -r s; do
    [ -n "$s" ] || continue
    # BridgeControl is compiled and linked from the canonical Bazel firmware
    # targets for Mega2560 and Nano ESP32. Do not rebuild the same production
    # firmware through Arduino CLI in the examples matrix.
    if [[ "$s" == "$EXAMPLES_DIR/BridgeControl/BridgeControl.ino" ]]; then
        echo "[ci_arduino] Skipping BridgeControl: production firmware is built by Bazel."
        continue
    fi
    SKETCHES+=("$s")
done < <(find "$EXAMPLES_DIR" -name "*.ino" | sort)

compile_board() {
    local FQBN="$1"
    local board_fail=0
    for sketch in "${SKETCHES[@]}"; do
        compile_sketch "$FQBN" "$sketch" || board_fail=1
    done
    return $board_fail
}

for FQBN in "${TARGET_BOARDS[@]}"; do
    compile_board "$FQBN" &
    pids+=($!)
done

# Wait for all board workers
for pid in "${pids[@]}"; do
    wait "$pid" || CRITICAL_FAIL=1
done

if [[ $CRITICAL_FAIL -ne 0 ]]; then
    echo "Critical compilation failure detected. Aborting."
    exit 1
fi

echo "--------------------------------------------------"
echo "All examples compiled successfully for ALL targets!"
