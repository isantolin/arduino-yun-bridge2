#include "hal/hal_internal.h"

#if !defined(ARDUINO_ARCH_AVR) && !defined(ARDUINO_ARCH_ESP32)

#include <BridgeFaultInjection.h>
#include <pw_log_avr/log_avr.h>
#include <stdlib.h>

#include <algorithm>

#include "protocol/rpc_protocol.h"
#include "security/security.h"

namespace bridge::hal::platform {

uint8_t rpcArch() { return rpc::RPC_ARCH_SAMD; }

bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }

bool isValidDigitalOutputPin(uint32_t pin) {
  return isValidDigitalPin(pin) &&
         !bridge::test::fault::consume(
             bridge::test::fault::FaultPoint::BRIDGE_OUTPUT_PIN_UNAVAILABLE);
}

bool isReservedSerialPin(uint32_t pin) { return pin < 2U; }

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
  using bridge::test::fault::FaultPoint;
  return bridge::hal::internal::run_sram_scratch_probe(
      bridge::test::fault::consume(FaultPoint::BRIDGE_SRAM_PROBE_FAIL),
      bridge::test::fault::consume(FaultPoint::BRIDGE_SRAM_COMPLEMENT_FAIL));
}

void initWatchdog() {}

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
  return internal::fillCounterNonce(secret, 0U, handshakes, out);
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

uint8_t digitalPinCount() { return NUM_DIGITAL_PINS; }

void installPanicHook(void (*)(int)) {}

void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }

}  // namespace bridge::hal

#endif  // !ARDUINO_ARCH_AVR && !ARDUINO_ARCH_ESP32
