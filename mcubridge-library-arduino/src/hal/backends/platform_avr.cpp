#include "hal/hal_platform.h"

#if defined(ARDUINO_ARCH_AVR)

#include <Arduino.h>
#include <EEPROM.h>
#include <avr/pgmspace.h>
#include <pw_platform_avr/platform.h>

#include <stdint.h>

#include <algorithm>
#include <array>

#include <pw_bytes/endian.h>

#include "config/bridge_config.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"
#include "hal/hal_internal.h"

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

void watchdogKick() { pw::platform::avr::WatchdogKick(); }

uint32_t getFreeMemory() { return pw::platform::avr::GetFreeMemory(); }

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
  EEPROM.put(update.write_slot_a ? slot_a_address : slot_b_address, update.next);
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
      secret, pw::span<const uint8_t>(counter_block.data(), counter_block.size()), out);
}

void fillBoardName(rpc_pb_Capabilities& caps) {
#if defined(ARDUINO_AVR_MEGA2560) || defined(ARDUINO_AVR_MEGA)
#define BRIDGE_BOARD_NAME "MEGA2560"
#elif defined(ARDUINO_AVR_YUN)
#define BRIDGE_BOARD_NAME "YUN"
#elif defined(ARDUINO_AVR_LEONARDO)
#define BRIDGE_BOARD_NAME "LEONARDO"
#elif defined(ARDUINO_AVR_UNO)
#define BRIDGE_BOARD_NAME "UNO"
#else
#define BRIDGE_BOARD_NAME "GENERIC"
#endif
  static const char board_name[] PROGMEM = BRIDGE_BOARD_NAME;
  const size_t board_name_size = sizeof(board_name) - 1U;
  const size_t caps_size = sizeof(caps.board_name) - 1U;
  const size_t length = std::min(board_name_size, caps_size);
  for (size_t i = 0; i < length; ++i) {
    caps.board_name[i] = static_cast<char>(pgm_read_byte(&board_name[i]));
  }
  caps.board_name[length] = '\0';
#undef BRIDGE_BOARD_NAME
}

bool hasHardwareSerial1() { return pw::platform::avr::HasHardwareSerial1(); }

[[noreturn]] void enterBootloader() { pw::platform::avr::EnterAtmega2560Bootloader(); }

}  // namespace bridge::hal::platform

namespace bridge::hal {
bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_AVR
