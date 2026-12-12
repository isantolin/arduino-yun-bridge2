#include "hal/hal_platform.h"

#if !defined(ARDUINO_ARCH_AVR) && !defined(ARDUINO_ARCH_ESP32) && \
    !defined(ARDUINO_ARCH_SAMD)

#include <BridgeFaultInjection.h>
#include <pw_bytes/endian.h>
#include <stdlib.h>

#include <algorithm>
#include <array>

#include "hal/hal_internal.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

namespace bridge::hal::platform {

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
}

uint8_t rpcArch() { return rpc::RPC_ARCH_SAMD; }

bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }

bool isValidDigitalOutputPin(uint32_t pin) {
  return isValidDigitalPin(pin) &&
         !bridge::test::fault::consume(
             bridge::test::fault::FaultPoint::BRIDGE_OUTPUT_PIN_UNAVAILABLE);
}

bool isReservedSerialPin(uint32_t pin) { return pin < 2U; }

void configureDigitalPin(uint8_t pin, bool output, bool initial_high,
                          bool pullup) {
  if (output) {
    ::digitalWrite(pin, initial_high ? HIGH : LOW);
    ::pinMode(pin, OUTPUT);
    return;
  }
  ::pinMode(pin, pullup ? INPUT_PULLUP : INPUT);
}

bool hasPhysicalEeprom() { return false; }

void watchdogKick() {}

uint32_t getFreeMemory() {
  if (bridge::test::fault::consume(
          bridge::test::fault::FaultPoint::BRIDGE_LOW_MEMORY)) {
    return 0U;
  }
  return 65535U;
}

void initStackCanary() {}

bool checkStackBoundary() {
  return !bridge::test::fault::consume(
      bridge::test::fault::FaultPoint::BRIDGE_STACK_BOUNDARY_FAIL);
}

StackWatermark getStackWatermark() {
  if (bridge::test::fault::consume(
          bridge::test::fault::FaultPoint::BRIDGE_STACK_WATERMARK_AVAILABLE)) {
    return {64U, 256U};
  }
  return {0U, 0U};
}

bool runSramScratchProbe() {
  // Bounded stack scratch probe: volatile accesses force real SRAM writes and
  // reads. Address-varying and complementary patterns catch more than a
  // constant fill, without sweeping or corrupting heap/application state.
  volatile uint8_t march_probe[32];
  constexpr uint8_t patterns[] = {0x00, 0xFF, 0x55, 0xAA};
  bool corrupt_primary = bridge::test::fault::consume(
      bridge::test::fault::FaultPoint::BRIDGE_SRAM_PROBE_FAIL);
  bool corrupt_complement = bridge::test::fault::consume(
      bridge::test::fault::FaultPoint::BRIDGE_SRAM_COMPLEMENT_FAIL);

  for (size_t pattern_index = 0; pattern_index < sizeof(patterns);
       ++pattern_index) {
    const uint8_t pattern = patterns[pattern_index];
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      march_probe[i] = static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
      if (corrupt_primary && i == 0U) {
        march_probe[i] = static_cast<uint8_t>(expected ^ 1U);
        corrupt_primary = false;
      }
      if (march_probe[i] != expected) return false;
    }

    const uint8_t inverse = static_cast<uint8_t>(~pattern);
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      march_probe[i] = static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
      if (corrupt_complement && i == 0U) {
        march_probe[i] = static_cast<uint8_t>(expected ^ 1U);
        corrupt_complement = false;
      }
      if (march_probe[i] != expected) return false;
    }
  }
  return true;
}

void initWatchdog() {}

uint64_t linkBootEpoch() { return 0U; }

bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH) return false;
  // Host-only fault injection exercises the firmware's fail-closed handshake
  // path without changing AVR or ESP32 nonce providers.
  if (bridge::test::fault::consume(
          bridge::test::fault::FaultPoint::BRIDGE_NONCE_READ_FAIL)) {
    rpc::security::secure_zero(out);
    return false;
  }
  static uint64_t handshakes = 0U;
  static_assert(rpc::RPC_HANDSHAKE_NONCE_LENGTH == sizeof(uint64_t) * 2U);
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> counter_block{};
  pw::bytes::CopyInOrder(pw::endian::big, uint64_t{0U}, counter_block.data());
  pw::bytes::CopyInOrder(pw::endian::big, handshakes,
                         counter_block.data() + sizeof(uint64_t));
  ++handshakes;
  return rpc::security::derive_mcu_nonce(
      secret,
      pw::span<const uint8_t>(counter_block.data(), counter_block.size()), out);
}

void fillBoardName(rpc_pb_Capabilities& caps) {
#if defined(BRIDGE_HOST_BOARD_METADATA_SAMD)
  constexpr char board_name[] = "SAMD21";
#else
  constexpr char board_name[] = "GENERIC";
#endif
  const size_t board_name_size = sizeof(board_name) - 1U;
  const size_t caps_size = sizeof(caps.board_name) - 1U;
  const size_t length = std::min(board_name_size, caps_size);
  std::copy_n(board_name, length, caps.board_name);
  caps.board_name[length] = '\0';
}

bool hasHardwareSerial1() { return false; }

[[noreturn]] void enterBootloader() { ::exit(0); }

}  // namespace bridge::hal::platform

namespace bridge::hal {
__attribute__((weak)) bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // !ARDUINO_ARCH_AVR && !ARDUINO_ARCH_ESP32
