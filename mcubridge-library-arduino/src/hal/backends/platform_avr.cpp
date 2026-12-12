#include "hal/hal_platform.h"

#if defined(ARDUINO_ARCH_AVR)

#include <Arduino.h>
#include <EEPROM.h>
#include <pw_bytes/endian.h>
#include <pw_digital_io_avr/digital_io.h>
#include <pw_platform_avr/platform.h>
#include <stdint.h>

#include <algorithm>
#include <array>

#include "config/bridge_config.h"
#include "hal/hal_internal.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

namespace bridge::hal::platform {
namespace {

struct LinkEpochUpdate {
  uint64_t next;
  bool write_slot_a;
};

LinkEpochUpdate next_link_epoch(uint64_t slot_a, uint64_t slot_b) {
  if (slot_a == UINT64_MAX) slot_a = 0U;
  if (slot_b == UINT64_MAX) slot_b = 0U;
  return {std::max(slot_a, slot_b) + 1U, slot_a <= slot_b};
}

}  // namespace

uint32_t nowMicros() { return pw::platform::avr::NowMicros(); }

void delayMilliseconds(uint32_t milliseconds) {
  pw::platform::avr::DelayMilliseconds(milliseconds);
}

void writePwm(uint8_t pin, uint8_t duty) {
  pw::platform::avr::WritePwm(pin, duty);
}

uint8_t rpcArch() { return rpc::RPC_ARCH_AVR; }

bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }

bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }

bool isReservedSerialPin(uint32_t pin) { return pin < 2U; }

void configureDigitalPin(uint8_t pin, bool output, bool initial_high,
                          bool pullup) {
  if (output) {
    pw::digital_io::ArduinoDigitalOut digital_out(
        pin, initial_high ? pw::digital_io::State::kActive
                          : pw::digital_io::State::kInactive);
    (void)digital_out.Enable();
    return;
  }
  pw::digital_io::ArduinoDigitalIn digital_in(pin, pullup);
  (void)digital_in.Enable();
}

bool hasPhysicalEeprom() { return E2END > 0U; }

void watchdogKick() { pw::platform::avr::WatchdogKick(); }

uint32_t getFreeMemory() {
  // Bridge reserves the first four free SRAM bytes for its stack-boundary
  // canary. Report usable space, not the raw heap-to-stack gap.
  constexpr uint32_t kCanaryReservationBytes =
      static_cast<uint32_t>(sizeof(STACK_CANARY_VALUE));
  const uint32_t available = pw::platform::avr::GetFreeMemory();
  return available > kCanaryReservationBytes
             ? available - kCanaryReservationBytes
             : 0U;
}

void initStackCanary() {
  pw::platform::avr::InitStackCanary(STACK_CANARY_VALUE);
}

bool checkStackBoundary() {
  return pw::platform::avr::CheckStackBoundary(STACK_CANARY_VALUE);
}

StackWatermark getStackWatermark() { return {0U, 0U}; }

bool runSramScratchProbe() { return pw::platform::avr::RunSramScratchProbe(); }

void initWatchdog() {
  pw::platform::avr::InitWatchdog(bridge::config::ENABLE_WATCHDOG);
}

uint64_t linkBootEpoch() {
  constexpr int slot_a_address = static_cast<int>(
      E2END + 1U - bridge::config::LINK_EPOCH_EEPROM_RESERVED_BYTES);
  constexpr int slot_b_address =
      slot_a_address + static_cast<int>(sizeof(uint64_t));
  uint64_t slot_a = 0U;
  uint64_t slot_b = 0U;
  EEPROM.get(slot_a_address, slot_a);
  EEPROM.get(slot_b_address, slot_b);
  const LinkEpochUpdate update = next_link_epoch(slot_a, slot_b);
  EEPROM.put(update.write_slot_a ? slot_a_address : slot_b_address,
             update.next);
  return update.next;
}

bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH) return false;
  static bool epoch_loaded = false;
  static uint64_t epoch = 0U;
  static uint64_t handshakes = 0U;
  if (!epoch_loaded) {
    epoch = linkBootEpoch();
    epoch_loaded = true;
  }
  static_assert(rpc::RPC_HANDSHAKE_NONCE_LENGTH == sizeof(uint64_t) * 2U);
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> counter_block{};
  pw::bytes::CopyInOrder(pw::endian::big, epoch, counter_block.data());
  pw::bytes::CopyInOrder(pw::endian::big, handshakes,
                         counter_block.data() + sizeof(uint64_t));
  ++handshakes;
  return rpc::security::derive_mcu_nonce(
      secret,
      pw::span<const uint8_t>(counter_block.data(), counter_block.size()), out);
}

void fillBoardName(rpc_pb_Capabilities& caps) {
  pw::platform::avr::CopyBoardName(caps.board_name, sizeof(caps.board_name));
}

bool hasHardwareSerial1() { return pw::platform::avr::HasHardwareSerial1(); }

[[noreturn]] void enterBootloader() {
  pw::platform::avr::EnterAtmega2560Bootloader();
}

}  // namespace bridge::hal::platform

namespace bridge::hal {
bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_AVR
