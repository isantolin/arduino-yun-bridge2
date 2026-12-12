#include "hal/hal_platform.h"

#if defined(ARDUINO_ARCH_SAMD)

#include <Arduino.h>
#include <FlashStorage.h>
#include <pw_bytes/endian.h>
#include <sam.h>

#include <algorithm>
#include <array>

#include "config/bridge_config.h"
#include "hal/hal_internal.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

extern "C" char __end__;

namespace bridge::hal::platform {
namespace {

// FlashStorage aligns each SAMD21 object to a 256-byte boundary. SAMD21 NVM
// rows are 256 bytes, so these independent objects occupy separate rows.
// Each boot updates only the older copy; a torn write leaves the other copy.
FlashStorage(link_epoch_slot_a, uint64_t);
FlashStorage(link_epoch_slot_b, uint64_t);

struct LinkEpochUpdate {
  uint64_t next;
  bool write_slot_a;
};

LinkEpochUpdate next_link_epoch(uint64_t slot_a, uint64_t slot_b) {
  const bool invalid_a = slot_a == UINT64_MAX;
  const bool invalid_b = slot_b == UINT64_MAX;
  if (invalid_a && invalid_b) return {0U, false};
  if (invalid_a) slot_a = 0U;
  if (invalid_b) slot_b = 0U;
  const uint64_t current = std::max(slot_a, slot_b);
  if (current == UINT64_MAX - 1U) return {0U, false};
  return {current + 1U, slot_a <= slot_b};
}

uint32_t stack_pointer() { return static_cast<uint32_t>(__get_MSP()); }

}  // namespace

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
}

uint8_t rpcArch() { return rpc::RPC_ARCH_SAMD; }

bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }

bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }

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

void watchdogKick() {
  WDT->CLEAR.reg = WDT_CLEAR_CLEAR_KEY;
  while (WDT->STATUS.bit.SYNCBUSY != 0U) {
  }
}

uint32_t getFreeMemory() {
  // The SAMD firmware uses the zero-heap profile. __end__ is the linker-
  // defined end of static data; the descending MSP bounds remaining headroom.
  const uint32_t heap_end = reinterpret_cast<uint32_t>(&__end__);
  const uint32_t sp = stack_pointer();
  return sp > heap_end ? sp - heap_end : 0U;
}

void initStackCanary() {
  // The common HAL owns the static stack sentinel. Headroom is measured
  // against the linker-provided static-data boundary.
}

bool checkStackBoundary() { return getFreeMemory() > 0U; }

StackWatermark getStackWatermark() { return {0U, 0U}; }

bool runSramScratchProbe() {
  volatile uint8_t scratch[32];
  constexpr uint8_t patterns[] = {0x00U, 0xFFU, 0x55U, 0xAAU};
  for (uint8_t pattern : patterns) {
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      scratch[i] = static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      if (scratch[i] !=
          static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i))) {
        return false;
      }
    }
  }
  return true;
}

void initWatchdog() {
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    if ((WDT->CTRL.reg & WDT_CTRL_ALWAYSON) == 0U) {
      WDT->CONFIG.reg = WDT_CONFIG_PER_11;
      while (WDT->STATUS.bit.SYNCBUSY != 0U) {
      }
      WDT->CTRL.reg |= WDT_CTRL_ENABLE;
      while (WDT->STATUS.bit.SYNCBUSY != 0U) {
      }
    }
    watchdogKick();
  }
}

uint64_t linkBootEpoch() {
  static bool loaded = false;
  static uint64_t epoch = 0U;
  if (loaded) return epoch;
  loaded = true;

  const uint64_t slot_a = link_epoch_slot_a.read();
  const uint64_t slot_b = link_epoch_slot_b.read();
  const LinkEpochUpdate update = next_link_epoch(slot_a, slot_b);
  if (update.next == 0U) return 0U;

  if (update.write_slot_a) {
    link_epoch_slot_a.write(update.next);
    if (link_epoch_slot_a.read() != update.next) return 0U;
  } else {
    link_epoch_slot_b.write(update.next);
    if (link_epoch_slot_b.read() != update.next) return 0U;
  }

  epoch = update.next;
  return epoch;
}

bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH || secret.empty()) {
    rpc::security::secure_zero(out);
    return false;
  }

  static bool epoch_loaded = false;
  static uint64_t epoch = 0U;
  static uint64_t handshakes = 0U;
  if (!epoch_loaded) {
    epoch = linkBootEpoch();
    epoch_loaded = true;
  }
  if (epoch == 0U || handshakes == UINT64_MAX) {
    rpc::security::secure_zero(out);
    return false;
  }

  static_assert(rpc::RPC_HANDSHAKE_NONCE_LENGTH == sizeof(uint64_t) * 2U);
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> counter_block{};
  pw::bytes::CopyInOrder(pw::endian::big, epoch, counter_block.data());
  pw::bytes::CopyInOrder(pw::endian::big, handshakes,
                         counter_block.data() + sizeof(uint64_t));
  ++handshakes;
  const bool ok = rpc::security::derive_mcu_nonce(
      secret,
      pw::span<const uint8_t>(counter_block.data(), counter_block.size()), out);
  if (!ok) rpc::security::secure_zero(out);
  return ok;
}

void fillBoardName(rpc_pb_Capabilities& caps) {
  constexpr char board_name[] = "Arduino Zero SAMD21G18A";
  const size_t length =
      std::min(sizeof(board_name) - 1U, sizeof(caps.board_name) - 1U);
  std::copy_n(board_name, length, caps.board_name);
  caps.board_name[length] = '\0';
}

bool hasHardwareSerial1() { return true; }

[[noreturn]] void enterBootloader() {
  ::noInterrupts();
  // The Arduino Zero bootloader enters its programming loop after a watchdog
  // reset. Use the shortest period for a deterministic, bounded transition.
  if ((WDT->CTRL.reg & WDT_CTRL_ALWAYSON) == 0U) {
    WDT->CONFIG.reg = WDT_CONFIG_PER_0;
    while (WDT->STATUS.bit.SYNCBUSY != 0U) {
    }
    WDT->CTRL.reg |= WDT_CTRL_ENABLE;
    while (WDT->STATUS.bit.SYNCBUSY != 0U) {
    }
  }
  for (;;) {
    __WFI();
  }
}

}  // namespace bridge::hal::platform

namespace bridge::hal {
bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_SAMD
