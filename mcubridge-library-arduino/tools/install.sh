#!/bin/bash
#
# McuBridge Arduino library install script - Robust version [SIL-2]
# This script installs the McuBridge library and its dependencies into the 
# Arduino libraries directory.

set -e
set -u

# Always work relative to the script location
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ROOT_DIR="$(cd "${LIB_ROOT}/.." && pwd)"

echo "================================================================================"
echo " McuBridge Arduino Library Installer"
echo "================================================================================"

# --- Path Detection ---
get_arduino_lib_dir() {
    if [ "${1:-}" != "" ]; then
        echo "$1"
        return
    fi
    case "$(uname)" in
        Darwin) echo "$HOME/Documents/Arduino/libraries" ;;
        Linux)
            if [ -d "$HOME/Arduino/libraries" ]; then
                echo "$HOME/Arduino/libraries"
            else
                echo "$HOME/Arduino/libraries"
            fi
            ;;
        *) echo "$HOME/Arduino/libraries" ;;
    esac
}

LIB_DIR=$(get_arduino_lib_dir "${1:-}")
echo "[INFO] Target directory: $LIB_DIR"
mkdir -p "$LIB_DIR"

# --- Dependency Management ---
download_zip() {
    local name=$1
    local url=$2
    local dest=$3

    if [ -f "$dest" ]; then return 0; fi
    echo "[INFO] Downloading $name..."
    if command -v curl >/dev/null 2>&1; then
        local h3_flag=""
        if curl --version 2>&1 | grep -qi "HTTP3"; then
            h3_flag="--http3"
        fi
        # Release hosting can intermittently return gateway errors in CI.
        # Retry transient failures, then fall back to wget rather than
        # failing immediately; the caller still verifies the pinned digest.
        if curl $h3_flag -fsSL --retry 8 --retry-all-errors --retry-delay 5 \
            --retry-max-time 600 --connect-timeout 30 --max-time 300 "$url" -o "$dest"; then
            return 0
        fi
        rm -f "$dest"
    fi

    if command -v wget >/dev/null 2>&1; then
        if wget --tries=8 --waitretry=5 --timeout=30 --read-timeout=300 -qO "$dest" "$url"; then
            return 0
        fi
        rm -f "$dest"
    fi

    echo "[ERROR] Unable to download $name with curl or wget." >&2
    return 1
}

# Marker file written only after a dependency has been fully staged and
# atomically moved into place. Its presence (with matching URL) is the sole
# source of truth for "already installed" — a single header/source file is
# not sufficient evidence, since a partially copied tree (e.g. a run
# interrupted by a CI timeout, disk pressure, or a concurrent invocation of
# this script against the same target directory) can still contain that one
# file while missing hundreds of others.
INSTALL_MARKER=".mcubridge_install_complete"

install_dependency() {
    local name=$1
    local url=$2
    local check_file=$3
    local target_base=${4:-"$LIB_DIR"}
    local expected_sha256=${5:-}

    mkdir -p "$target_base"
    local lock_file="$target_base/.${name}.install.lock"

    # Serialize concurrent invocations of this script against the same
    # target_base (e.g. parallel tox environments or agents sharing a
    # checkout). Without this lock, two processes can interleave
    # rm -rf/cp -a on the same destination and leave a corrupted,
    # partially-populated directory that the next run would otherwise
    # trust as "installed".
    (
        flock -x 200

        if [ -f "$target_base/$name/$INSTALL_MARKER" ] && \
           grep -qxF "$url" "$target_base/$name/$INSTALL_MARKER" && \
           { [ -f "$target_base/$name/$check_file" ] || \
             [ -f "$target_base/$name/src/$check_file" ] || \
             [ -f "$target_base/$name/etl/$check_file" ]; }; then
            echo "[INFO] $name already installed."
            exit 0
        fi

        echo "[WARN] $name missing or incomplete. Installing..."
        local tmp_dir
        tmp_dir=$(mktemp -d -p "$target_base")
        local zip_path="$tmp_dir/$name.zip"

        if ! download_zip "$name" "$url" "$zip_path"; then
            echo "[ERROR] Failed to download $name." >&2
            rm -rf "$tmp_dir"
            exit 1
        fi

        if [ -n "$expected_sha256" ]; then
            if ! printf '%s  %s\n' "$expected_sha256" "$zip_path" | sha256sum --check --status; then
                echo "[ERROR] SHA-256 verification failed for $name." >&2
                rm -rf "$tmp_dir"
                exit 1
            fi
        fi

        case "$url" in
            *.tar.bz2) tar -xjf "$zip_path" -C "$tmp_dir" ;;
            *.tar.gz) tar -xzf "$zip_path" -C "$tmp_dir" ;;
            *) unzip -q "$zip_path" -d "$tmp_dir" ;;
        esac
        # Find the directory that contains the files (excluding the zip itself)
        local extracted_root
        extracted_root=$(find "$tmp_dir" -maxdepth 1 -type d ! -path "$tmp_dir" | head -n1)

        if [ -z "$extracted_root" ]; then
            echo "[ERROR] Could not find extracted directory for $name." >&2
            rm -rf "$tmp_dir"
            exit 1
        fi

        # Stage the full copy in a private, not-yet-visible directory. Only
        # once staging is fully complete do we write the completion marker
        # and atomically rename it into its final place (mv is atomic within
        # the same filesystem). This guarantees "$target_base/$name" is
        # never observable in a partially-copied state: it is either the
        # previous complete install, absent, or the new complete install.
        local staged_dir="$tmp_dir/staged-$name"
        mkdir -p "$staged_dir"
        cp -a "$extracted_root/." "$staged_dir/"
        printf '%s\n' "$url" > "$staged_dir/$INSTALL_MARKER"

        rm -rf "$target_base/$name"
        mv "$staged_dir" "$target_base/$name"

        echo "[OK] $name installed."
        rm -rf "$tmp_dir"
    ) 200>"$lock_file"
}

# --- [AUTO-GENERATED C++ DEPENDENCIES BEGIN] ---
ETL_VERSION="20.49.0"
NANOPB_VERSION="0.4.9.1"
NANOPB_CORE_FILES=("pb.h" "pb_common.h" "pb_common.c" "pb_decode.h" "pb_decode.c" "pb_encode.h" "pb_encode.c")
WOLFSSL_VERSION="5.8.4"
WOLFSSL_SHA256="a3199eb282afdff6ed7ee438a175842a8c425a4264022019153e430def20ef96"
FLASHSTORAGE_VERSION="1.0.0"
FLASHSTORAGE_SHA256="2f5a349e1c5dc4ec7f7e22268c0f998af3f471b98ed873abd6e671ac67940e39"
# --- [AUTO-GENERATED C++ DEPENDENCIES END] ---

# 1. Official Dependencies (Library Manager)
# Install and patch dependencies in LIB_DIR directly.
rm -rf "$LIB_DIR/Embedded_Template_Library_ETL"
install_dependency "Embedded_Template_Library" "https://codeload.github.com/ETLCPP/etl/zip/refs/tags/${ETL_VERSION}" "include/etl/algorithm.h" "$LIB_DIR"
if [ -d "$LIB_DIR/Embedded_Template_Library" ]; then
    mkdir -p "$LIB_DIR/Embedded_Template_Library/src"
    cp -ru "$LIB_DIR/Embedded_Template_Library/include/"* "$LIB_DIR/Embedded_Template_Library/src/" 2>/dev/null || true
    cp -ru "$LIB_DIR/Embedded_Template_Library/include/"* "$LIB_DIR/Embedded_Template_Library/" 2>/dev/null || true
    if [ -f "$LIB_DIR/Embedded_Template_Library/arduino/Embedded_Template_Library.h" ]; then
        cp "$LIB_DIR/Embedded_Template_Library/arduino/Embedded_Template_Library.h" "$LIB_DIR/Embedded_Template_Library/src/Embedded_Template_Library.h"
        cp "$LIB_DIR/Embedded_Template_Library/arduino/Embedded_Template_Library.h" "$LIB_DIR/Embedded_Template_Library/Embedded_Template_Library.h"
    fi
    if ! grep -q "includes=" "$LIB_DIR/Embedded_Template_Library/library.properties" 2>/dev/null; then
        echo "includes=Embedded_Template_Library.h,etl/algorithm.h" >> "$LIB_DIR/Embedded_Template_Library/library.properties"
    fi
fi

WOLFSSL_URL="https://downloads.arduino.cc/libraries/github.com/wolfSSL/wolfssl-${WOLFSSL_VERSION}.zip"
install_dependency "wolfssl" "$WOLFSSL_URL" "library.properties" "$LIB_DIR" "$WOLFSSL_SHA256"
WOLFSSL_LIB="$LIB_DIR/wolfssl"
if [ ! -d "$WOLFSSL_LIB/src" ]; then
    echo "[ERROR] wolfssl source directory not found: $WOLFSSL_LIB/src" >&2
    exit 1
fi
WOLFSSL_SETTINGS_TMP="$(mktemp "$WOLFSSL_LIB/src/.user_settings.XXXXXX")"
if ! cp "$LIB_ROOT/src/config/wolfssl_user_settings.h" "$WOLFSSL_SETTINGS_TMP"; then
    rm -f "$WOLFSSL_SETTINGS_TMP"
    exit 1
fi
if ! mv -f "$WOLFSSL_SETTINGS_TMP" "$WOLFSSL_LIB/src/user_settings.h"; then
    rm -f "$WOLFSSL_SETTINGS_TMP"
    exit 1
fi

# FlashStorage (SAMD21 NVM row storage for the ADR-0005 link boot epoch).
FLASHSTORAGE_URL="https://downloads.arduino.cc/libraries/github.com/cmaglie/FlashStorage-${FLASHSTORAGE_VERSION}.zip"
install_dependency "FlashStorage" "$FLASHSTORAGE_URL" "src/FlashStorage.h" "$LIB_DIR" "$FLASHSTORAGE_SHA256"

# Pigweed AVR Arduino libraries are exported by the port's Bazel target.
if [ ! -f "${ROOT_DIR}/third_party/avr_pigweed_port/MODULE.bazel" ]; then
    echo "[ERROR] AVR Pigweed port submodule is missing." >&2
    exit 1
fi
if ! command -v bazel >/dev/null 2>&1; then
    echo "[ERROR] Bazel is required to export PigweedAVR; install Bazelisk and retry." >&2
    exit 1
fi
bash "${ROOT_DIR}/tools/ci/check_avr_pigweed_upstream_only.sh"
(
    cd "${ROOT_DIR}"
    bazel build --config=avr @avr_pigweed_port//:arduino_library_export
    export_dir="$(bazel cquery --config=avr --output=files @avr_pigweed_port//:arduino_library_export)"
    if [ -z "$export_dir" ]; then
        echo "[ERROR] Bazel did not report the Arduino library export tree." >&2
        exit 1
    fi
    case "$export_dir" in
        /*) ;;
        *) export_dir="${ROOT_DIR}/$export_dir" ;;
    esac
    for library in PigweedAVR Nanopb; do
        if [ ! -d "$export_dir/$library" ]; then
            echo "[ERROR] Bazel export is missing $library: $export_dir" >&2
            exit 1
        fi
        rm -rf "$LIB_DIR/$library"
        cp -a "$export_dir/$library" "$LIB_DIR/$library"
    done
)


# --- Nanopb Core C Files ---
# Since these are ignored by .gitignore, we download them dynamically if missing.
install_nanopb_core() {
    local target_dir="${LIB_ROOT}/src"
    local version="nanopb-${NANOPB_VERSION}"
    local base_url="https://raw.githubusercontent.com/nanopb/nanopb/${version}"
    local files=("${NANOPB_CORE_FILES[@]}")

    mkdir -p "$target_dir"
    for f in "${files[@]}"; do
        local dest="$target_dir/$f"
        if [ ! -f "$dest" ]; then
            echo "[INFO] Downloading Nanopb core file: $f..."
            if ! download_zip "$f" "$base_url/$f" "$dest"; then
                echo "[ERROR] Failed to download $f from $base_url/$f" >&2
                return 1
            fi
        fi
    done
}

install_nanopb_core

# AVR uses 32-bit double while protobuf wire-format doubles remain fixed64.
# Nanopb's opt-in conversion preserves the wire schema and converts at the
# MCU boundary only. Keep this conditional in the vendored header so Arduino
# IDE builds receive the same compatibility as CI builds.
NANOPB_HEADER="${LIB_ROOT}/src/pb.h"
AVR_DOUBLE_CONFIG='#if defined(__AVR__) && !defined(PB_CONVERT_DOUBLE_FLOAT)
#define PB_CONVERT_DOUBLE_FLOAT 1
#endif'
if ! grep -qF "$AVR_DOUBLE_CONFIG" "$NANOPB_HEADER"; then
    tmp_header=$(mktemp "${NANOPB_HEADER}.XXXXXX")
    {
        printf '%s\n\n' "$AVR_DOUBLE_CONFIG"
        cat "$NANOPB_HEADER"
    } > "$tmp_header"
    mv "$tmp_header" "$NANOPB_HEADER"
fi

if [ ! -d "${LIB_ROOT}/src" ]; then
    echo "[ERROR] Source directory not found: ${LIB_ROOT}/src" >&2
    exit 1
fi

LIB_DST="$LIB_DIR/McuBridge"
echo "[INFO] Installing McuBridge to $LIB_DST..."

rm -rf "$LIB_DST"
mkdir -p "$LIB_DST"

cp -a "${LIB_ROOT}/library.properties" "$LIB_DST/"
cp -a "${LIB_ROOT}/src" "$LIB_DST/"
if [ -d "${LIB_ROOT}/examples" ]; then
    cp -a "${LIB_ROOT}/examples" "$LIB_DST/"
fi

echo "================================================================================"
echo "[SUCCESS] McuBridge and dependencies installed successfully."
echo "================================================================================"
