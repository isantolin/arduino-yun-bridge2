#include "hal/hal_platform.h"

#if defined(ARDUINO_ARCH_ESP32)

#include <Arduino.h>
#include <esp_random.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <algorithm>
#include <array>

#include "config/bridge_config.h"
#include "hal/hal_internal.h"
#include "protocol/rpc_protocol.h"

namespace bridge::hal::platform {

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
}

uint8_t rpcArch() { return rpc::RPC_ARCH_ESP32; }

bool isValidDigitalPin(uint32_t pin) {
  return pin < digitalPinCount() &&
         digitalPinIsValid(static_cast<uint8_t>(pin));
}

bool isValidDigitalOutputPin(uint32_t pin) {
  return isValidDigitalPin(pin) &&
         digitalPinCanOutput(static_cast<uint8_t>(pin));
}

bool isReservedSerialPin(uint32_t pin) {
  (void)pin;
  return false;
}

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

void watchdogKick() { (void)esp_task_wdt_reset(); }

uint32_t getFreeMemory() { return static_cast<uint32_t>(ESP.getFreeHeap()); }

void initStackCanary() {}

bool checkStackBoundary() { return true; }

StackWatermark getStackWatermark() {
  const uint32_t budget = static_cast<uint32_t>(getArduinoLoopTaskStackSize());
  const uint32_t min_free =
      static_cast<uint32_t>(uxTaskGetStackHighWaterMark(nullptr));
  if (budget == 0U) return {0U, 0U};
  const uint32_t used = (budget >= min_free) ? (budget - min_free) : budget;
  return {used, budget};
}

bool runSramScratchProbe() {
  // Bounded stack scratch probe with volatile SRAM accesses. This does not
  // sweep the heap or overwrite application-owned memory.
  volatile uint8_t scratch[32];
  constexpr uint8_t patterns[] = {0x00, 0xFF, 0x55, 0xAA};
  for (uint8_t pattern : patterns) {
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      scratch[i] = static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
      if (scratch[i] != expected) return false;
    }
    const uint8_t inverse = static_cast<uint8_t>(~pattern);
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      scratch[i] = static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
    }
    for (size_t i = 0; i < sizeof(scratch); ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
      if (scratch[i] != expected) return false;
    }
  }
  return true;
}

void initWatchdog() {
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    const esp_task_wdt_config_t config = {
        .timeout_ms = 4000U,
        .idle_core_mask = 0U,
        .trigger_panic = true,
    };
    if (esp_task_wdt_reconfigure(&config) != ESP_OK) {
      (void)esp_task_wdt_init(&config);
    }
    (void)esp_task_wdt_add(nullptr);
  }
}

uint64_t linkBootEpoch() { return 0U; }

bool fillLinkNonce(pw::span<const uint8_t>, pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH) return false;
  esp_fill_random(out.data(), out.size());
  return true;
}

void fillBoardName(rpc_pb_Capabilities& caps) {
  constexpr char board_name[] = "ESP32";
  const size_t board_name_size = sizeof(board_name) - 1U;
  const size_t caps_size = sizeof(caps.board_name) - 1U;
  const size_t length = std::min(board_name_size, caps_size);
  std::copy_n(board_name, length, caps.board_name);
  caps.board_name[length] = '\0';
}

bool hasHardwareSerial1() { return false; }

[[noreturn]] void enterBootloader() {
  ESP.restart();
  ::delay(20);
  __builtin_trap();
}

}  // namespace bridge::hal::platform

namespace bridge::hal {
bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}
}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_ESP32
