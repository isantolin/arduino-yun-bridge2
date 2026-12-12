/**
 * @file hal.h
 * @brief Hardware Abstraction Layer for Arduino MCU Bridge v2.
 */
#ifndef BRIDGE_HAL_H
#define BRIDGE_HAL_H

// Arduino.h exports function-like min/max/abs/round macros. Remove them before
// including the C++ standard headers so they cannot corrupt std::chrono
// declarations when a translation unit included Arduino.h first.
#include <Arduino.h>
#undef min
#undef max
#undef abs
#undef round

#include <pw_bytes/span.h>
#include <pw_chrono/system_clock.h>
#include <pw_status/status.h>
#include <stdint.h>

#include <chrono>
#include <string_view>

#include "protocol/mcu_wire.pb.h"

namespace bridge::hal {

/**
 * @brief Monotonic millisecond timestamp sourced from pw::chrono::SystemClock.
 */
// Microsecond counter for RPC timestamps and execution-time metrics.
uint32_t nowMicros();
void delayMilliseconds(uint32_t milliseconds);
// PWM remains a HAL-owned peripheral until Pigweed exposes an upstream facade.
void writePwm(uint8_t pin, uint8_t duty);

inline uint32_t nowMillis() {
  const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
      pw::chrono::SystemClock::now().time_since_epoch());
  return static_cast<uint32_t>(elapsed.count());
}

/**
 * @brief Force all safety-critical pins to a safe state (e.g. LOW/Input).
 */
void forceSafeState();

void installPanicHook(void (*hook)(int));
using LogSink = void (*)(uint8_t level, const uint8_t* data, size_t size);
void setLogSink(LogSink sink);

uint8_t digitalPinCount();
bool isValidDigitalPin(uint32_t pin);
bool isValidDigitalOutputPin(uint32_t pin);
bool isReservedSerialPin(uint32_t pin);

/**
 * @brief Kick/reset the hardware watchdog timer.
 */
void watchdog_kick();

/**
 * @brief Get the amount of free RAM available.
 * @return Free bytes or default_free_memory if detection fails.
 */
uint32_t getFreeMemory();

/**
 * @brief Validate if a pin number is valid for the current board.
 * @param pin The pin number to validate.
 * @return true if valid, false otherwise.
 */

/**
 * @brief Initialize hardware specific features (e.g. Watchdog).
 */
void init();

/**
 * @brief Check if a functional SD card is present and initialized.
 * @return true if SD is available, false otherwise.
 */
bool hasSD();

/**
 * @brief Remove a file from the SD card.
 */
pw::Status removeFile(std::string_view path);

/**
 * @brief Populate MCU capabilities directly into the Protobuf message.
 */
void fillCapabilities(rpc_pb_Capabilities& caps);

enum class SafetyPinState : uint8_t {
  SAFE_PIN_LOW = 0,
  SAFE_PIN_HIGH = 1,
  SAFE_PIN_INPUT = 2,
  SAFE_PIN_INPUT_PULLUP = 3
};

/**
 * Resolve and apply the board's default safe state for a pin.
 *
 * Returns false for invalid pins and reserved serial pins that must remain
 * unchanged. On success, applied_state is the state actually configured,
 * including the input-pullup fallback when the pin cannot drive an output.
 */
bool applyDefaultSafetyPinState(uint8_t pin, SafetyPinState& applied_state);

/**
 * @brief Apply designated safe state to a specific pin.
 */
void applySafetyPin(uint8_t pin, SafetyPinState state);

/**
 * @brief [SIL-2] Value of the stack boundary sentinel canary.
 */
inline constexpr uint32_t STACK_CANARY_VALUE = 0x55AA55AA;

/**
 * [SIL-2] Minimum safe stack margin (in bytes) before considering stack
 * overflow.
 */
inline constexpr uint16_t MIN_STACK_MARGIN_BYTES = 64;

/**
 * @brief [SIL-2] Initialize the stack canary sentinel at the memory boundary.
 */
void initStackCanary();

/**
 * @brief [SIL-2] Verify stack integrity and check for stack overflow.
 * @return true if stack is intact and margin is safe, false if
 * overflow/corrupt.
 */
bool checkStackOverflow();

struct StackWatermark {
  uint32_t used_bytes;
  uint32_t budget_bytes;
};

/**
 * @brief Measure runtime stack high-water usage and total stack budget.
 *
 * On ESP32-S3, queries FreeRTOS `uxTaskGetStackHighWaterMark(nullptr)` against
 * `getArduinoLoopTaskStackSize()`.
 * Returns `{0, 0}` on targets that rely on external cycle-accurate SP tracking.
 */
StackWatermark getStackWatermark();

/**
 * @brief Run Power-On Self-Tests (bounded SRAM scratch probe, stack checks,
 * and optional cryptographic KATs).
 * @return true if all self-tests pass, false otherwise.
 */
bool run_power_on_self_tests();

/**
 * @brief Fill `out` (16 bytes) with the MCU's handshake nonce (ADR-0005).
 *
 * ESP32 uses the hardware RNG. Other boards derive it from the shared secret
 * and a never-repeating counter block (linkBootEpoch() || handshake count),
 * so the value never repeats for the same secret.
 */
bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out);

/**
 * @brief Return this boot's link epoch, persisted before the first nonce.
 *
 * AVR keeps it in the reserved EEPROM tail (incremented once per boot that
 * performs a handshake). Boards without persistent storage support return 0,
 * which keeps nonces unique within a boot only.
 */
uint64_t linkBootEpoch();

/**
 * @brief [SIL-2] Enter MCU bootloader. Flushes state and triggers a
 * watchdog-driven reset into the bootloader. This function does not return.
 */
[[noreturn]] void enterBootloader();

}  // namespace bridge::hal

#endif  // BRIDGE_HAL_H
