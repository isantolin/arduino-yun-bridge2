#include "hal/hal_platform.h"

#if defined(ARDUINO_ARCH_AVR)

#include <Arduino.h>
#include <EEPROM.h>
#include <avr/pgmspace.h>
#include <avr/wdt.h>

#include <stdint.h>

#include <algorithm>
#include <array>

#include <pw_bytes/endian.h>

#include "config/bridge_config.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"
#include "hal/hal_internal.h"

extern "C" {
extern char* __brkval;
extern char __heap_start;
}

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

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
}

uint8_t rpcArch() { return rpc::RPC_ARCH_AVR; }

bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }

bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }

void watchdogKick() { wdt_reset(); }

uint32_t getFreeMemory() {
  int stack_marker;
  const uintptr_t heap_end =
      __brkval == nullptr ? reinterpret_cast<uintptr_t>(&__heap_start)
                          : reinterpret_cast<uintptr_t>(__brkval);
  return static_cast<uint32_t>(reinterpret_cast<uintptr_t>(&stack_marker) -
                               heap_end);
}

void initStackCanary() {
  char* heap_ptr = (__brkval == nullptr ? &__heap_start : __brkval);
  *reinterpret_cast<volatile uint32_t*>(heap_ptr) = STACK_CANARY_VALUE;
}

bool checkStackBoundary() {
  char* heap_ptr = (__brkval == nullptr ? &__heap_start : __brkval);
  return *reinterpret_cast<volatile uint32_t*>(heap_ptr) == STACK_CANARY_VALUE;
}

StackWatermark getStackWatermark() { return {0U, 0U}; }

bool runSramScratchProbe() {
  // Bounded stack scratch probe: volatile accesses force real SRAM writes and
  // reads. Address-varying and complementary patterns catch more than a
  // constant fill, without sweeping or corrupting heap/application state.
  volatile uint8_t march_probe[32];
  static const uint8_t patterns[] PROGMEM = {0x00, 0xFF, 0x55, 0xAA};

  for (size_t pattern_index = 0;
       pattern_index < sizeof(patterns);
       ++pattern_index) {
    const uint8_t pattern = pgm_read_byte(&patterns[pattern_index]);
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      march_probe[i] = static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
      if (march_probe[i] != expected) return false;
    }

    const uint8_t inverse = static_cast<uint8_t>(~pattern);
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      march_probe[i] =
          static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(march_probe); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
      if (march_probe[i] != expected) return false;
    }
  }
  return true;
}

void initWatchdog() {
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    wdt_enable(WDTO_4S);
  }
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

bool hasHardwareSerial1() {
#if defined(HAVE_HWSERIAL1)
  return true;
#else
  return false;
#endif
}

[[noreturn]] void enterBootloader() {
  *reinterpret_cast<volatile uint16_t*>(0x0800U) = 0x7777U;
  wdt_enable(WDTO_15MS);
  ::delay(20);
  __builtin_trap();
}

}  // namespace bridge::hal::platform

namespace bridge::hal {
bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_AVR
