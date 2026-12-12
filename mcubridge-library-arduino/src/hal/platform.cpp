#include "hal/hal_internal.h"

// Bazel is authoritative in CI and firmware builds. Keep only this narrow
// fallback for independent Arduino CLI example builds.
#if !defined(BRIDGE_PLATFORM_AVR) && !defined(BRIDGE_PLATFORM_ESP32) && \
    !defined(BRIDGE_PLATFORM_HOST)
#if defined(ARDUINO_ARCH_AVR)
#define BRIDGE_PLATFORM_AVR 1
#elif defined(ARDUINO_ARCH_ESP32)
#define BRIDGE_PLATFORM_ESP32 1
#else
#error "Select a supported Bridge platform through Bazel or Arduino architecture"
#endif
#endif

#if (defined(BRIDGE_PLATFORM_AVR) + defined(BRIDGE_PLATFORM_ESP32) + \
     defined(BRIDGE_PLATFORM_HOST)) != 1
#error "Select exactly one Bridge platform"
#endif

#include <Arduino.h>
#include <stdint.h>

#include <algorithm>

#include "config/bridge_config.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

#if defined(BRIDGE_PLATFORM_AVR)

#include <EEPROM.h>
#include <pw_assert_avr/assert_avr.h>
#include <pw_log_avr/log_avr.h>
#include <pw_platform_avr/platform.h>

#elif defined(BRIDGE_PLATFORM_ESP32)

#include <esp_random.h>
#include <esp_task_wdt.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <pw_assert_nano_esp32.h>
#include <pw_log_avr/log_avr.h>

#elif defined(BRIDGE_PLATFORM_HOST)

#include <BridgeFaultInjection.h>
#include <pw_log_avr/log_avr.h>
#include <stdlib.h>

#endif

#if defined(BRIDGE_PLATFORM_ESP32)
namespace {

void (*g_panic_hook)(int) = nullptr;

void InvokePanicHook() {
  if (g_panic_hook != nullptr) {
    g_panic_hook(0);
  }
}

}  // namespace
#endif

namespace bridge::hal {

uint8_t digitalPinCount() {
#if defined(BRIDGE_PLATFORM_AVR)
  return pw::platform::avr::DigitalPinCount();
#else
  return NUM_DIGITAL_PINS;
#endif
}

void installPanicHook(void (*hook)(int)) {
#if defined(BRIDGE_PLATFORM_AVR)
  pw_assert_avr_SetPanicHook(hook);
#elif defined(BRIDGE_PLATFORM_ESP32)
  g_panic_hook = hook;
  pw_assert_nano_esp32_SetPanicHook(InvokePanicHook);
#else
  (void)hook;
#endif
}

void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }

}  // namespace bridge::hal

namespace bridge::hal::platform {
namespace {

#if !defined(BRIDGE_PLATFORM_AVR)
void copyBoardName(rpc_pb_Capabilities& caps, const char* name,
                   size_t name_size) {
  const size_t capacity = sizeof(caps.board_name) - 1U;
  const size_t length = std::min(name_size, capacity);
  std::copy_n(name, length, caps.board_name);
  caps.board_name[length] = '\0';
}
#endif

#if defined(BRIDGE_PLATFORM_AVR)

struct LinkEpochUpdate {
  uint64_t next;
  bool write_slot_a;
};

LinkEpochUpdate next_link_epoch(uint64_t slot_a, uint64_t slot_b) {
  if (slot_a == UINT64_MAX) slot_a = 0U;
  if (slot_b == UINT64_MAX) slot_b = 0U;
  return {std::max(slot_a, slot_b) + 1U, slot_a <= slot_b};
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

#endif

}  // namespace

#if defined(BRIDGE_PLATFORM_AVR)

uint8_t rpcArch() { return rpc::RPC_ARCH_AVR; }
bool isValidDigitalPin(uint32_t pin) { return pin < digitalPinCount(); }
bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }
bool isReservedSerialPin(uint32_t pin) { return pin < 2U; }
bool hasPhysicalEeprom() { return E2END > 0U; }
void watchdogKick() { pw::platform::avr::WatchdogKick(); }

uint32_t getFreeMemory() {
  constexpr uint32_t kCanaryReservationBytes =
      static_cast<uint32_t>(sizeof(STACK_CANARY_VALUE));
  const uint32_t available = pw::platform::avr::GetFreeMemory();
  return available > kCanaryReservationBytes
             ? available - kCanaryReservationBytes
             : 0U;
}
void initStackCanary() { pw::platform::avr::InitStackCanary(STACK_CANARY_VALUE); }
bool checkStackBoundary() {
  return pw::platform::avr::CheckStackBoundary(STACK_CANARY_VALUE);
}
StackWatermark getStackWatermark() { return {0U, 0U}; }
bool runSramScratchProbe() { return pw::platform::avr::RunSramScratchProbe(); }
void initWatchdog() {
  pw::platform::avr::InitWatchdog(bridge::config::ENABLE_WATCHDOG);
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
  return internal::fillCounterNonce(secret, epoch, handshakes, out);
}
void fillBoardName(rpc_pb_Capabilities& caps) {
  pw::platform::avr::CopyBoardName(caps.board_name, sizeof(caps.board_name));
}
bool hasHardwareSerial1() { return pw::platform::avr::HasHardwareSerial1(); }
[[noreturn]] void enterBootloader() {
  pw::platform::avr::EnterAtmega2560Bootloader();
}

#elif defined(BRIDGE_PLATFORM_ESP32)

uint8_t rpcArch() { return rpc::RPC_ARCH_ESP32; }
bool isValidDigitalPin(uint32_t pin) {
  return pin < digitalPinCount() &&
         digitalPinIsValid(static_cast<uint8_t>(pin));
}
bool isValidDigitalOutputPin(uint32_t pin) {
  return isValidDigitalPin(pin) &&
         digitalPinCanOutput(static_cast<uint8_t>(pin));
}
bool isReservedSerialPin(uint32_t) { return false; }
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
  return internal::run_sram_scratch_probe(false, false);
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
  constexpr char kBoardName[] = "ESP32";
  copyBoardName(caps, kBoardName, sizeof(kBoardName) - 1U);
}
bool hasHardwareSerial1() { return false; }
[[noreturn]] void enterBootloader() {
  ESP.restart();
  ::delay(20);
  __builtin_trap();
}

#else  // BRIDGE_PLATFORM_HOST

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
  return internal::run_sram_scratch_probe(
      bridge::test::fault::consume(FaultPoint::BRIDGE_SRAM_PROBE_FAIL),
      bridge::test::fault::consume(FaultPoint::BRIDGE_SRAM_COMPLEMENT_FAIL));
}
void initWatchdog() {}
bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH) return false;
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
  constexpr char kBoardName[] = "SAMD21";
#else
  constexpr char kBoardName[] = "GENERIC";
#endif
  copyBoardName(caps, kBoardName, sizeof(kBoardName) - 1U);
}
bool hasHardwareSerial1() { return false; }
[[noreturn]] void enterBootloader() { ::exit(0); }

#endif

}  // namespace bridge::hal::platform
