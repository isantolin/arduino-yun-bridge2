#include "hal/hal_internal.h"

#if defined(ARDUINO_ARCH_ESP32)

#include <Arduino.h>
#include <esp_random.h>
#include <esp_task_wdt.h>
#include <pw_log_avr/log_avr.h>
#include <pw_assert_nano_esp32.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>

#include <algorithm>

#include "config/bridge_config.h"
#include "protocol/rpc_protocol.h"

namespace {

void (*g_panic_hook)(int) = nullptr;

void InvokePanicHook() {
  if (g_panic_hook != nullptr) {
    g_panic_hook(0);
  }
}

}  // namespace

namespace bridge::hal::platform {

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
  return bridge::hal::internal::run_sram_scratch_probe(false, false);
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

uint8_t digitalPinCount() { return NUM_DIGITAL_PINS; }

void installPanicHook(void (*hook)(int)) {
  g_panic_hook = hook;
  pw_assert_nano_esp32_SetPanicHook(InvokePanicHook);
}

void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }

}  // namespace bridge::hal

#endif  // ARDUINO_ARCH_ESP32
