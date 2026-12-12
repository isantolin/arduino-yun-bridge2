#!/usr/bin/env bash
# Install one declared CI APT package group on the current isolated runner.
# Package groups centralize the inventory; each job still provisions its own runner.
set -euo pipefail

group="${1:-}"
case "$group" in
  static-analysis)
    packages=(cppcheck clang-tidy)
    ;;
  avr-port-build)
    packages=(g++ make)
    ;;
  emulation)
    packages=(socat)
    ;;
  arm-toolchain)
    packages=(gcc-arm-none-eabi libnewlib-arm-none-eabi libstdc++-arm-none-eabi-newlib)
    ;;
  qemu-runtime)
    packages=(libgcrypt20 libpixman-1-0 libsdl2-2.0-0 libslirp0)
    ;;
  fleet-mesh)
    packages=(libgcrypt20 libpixman-1-0 libsdl2-2.0-0 libslirp0 gcc-avr avr-libc)
    ;;
  gateway-build)
    packages=(build-essential)
    ;;
  openwrt-build)
    packages=(
      build-essential clang flex bison g++ gawk gcc-multilib g++-multilib
      gettext git libncurses-dev libssl-dev rsync unzip zlib1g-dev file
      wget zstd protobuf-compiler rpm
    )
    ;;
  openwrt-verify)
    packages=(qemu-system-mips python3-pexpect wget e2fsprogs)
    ;;
  publish)
    packages=(unzip)
    ;;
  ccache)
    packages=(ccache)
    ;;
  *)
    echo "Usage: $0 {static-analysis|avr-port-build|emulation|arm-toolchain|qemu-runtime|fleet-mesh|gateway-build|openwrt-build|openwrt-verify|publish|ccache}" >&2
    exit 2
    ;;
esac

exec bash "$(dirname "$0")/apt_update_with_fallback.sh" "${packages[@]}"
