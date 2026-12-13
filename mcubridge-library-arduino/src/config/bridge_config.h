#ifndef BRIDGE_CONFIG_H
#define BRIDGE_CONFIG_H

#include <Arduino.h>
#include <stdint.h>

#ifdef min
#undef min
#endif
#ifdef max
#undef max
#endif
#ifdef abs
#undef abs
#endif
#ifdef round
#undef round
#endif

#include "protocol/rpc_hw_config.h"
#include "protocol/rpc_protocol.h"

#if defined(ARDUINO_ARCH_ESP32)
#ifndef PIN_SPI_SS
#define PIN_SPI_SS SS
#endif
#ifndef PIN_SPI_MOSI
#define PIN_SPI_MOSI MOSI
#endif
#ifndef PIN_SPI_MISO
#define PIN_SPI_MISO MISO
#endif
#ifndef PIN_SPI_SCK
#define PIN_SPI_SCK SCK
#endif
#ifndef PIN_WIRE_SDA
#define PIN_WIRE_SDA SDA
#endif
#ifndef PIN_WIRE_SCL
#define PIN_WIRE_SCL SCL
#endif
#endif

#if defined(ARDUINO_ARCH_SAMD)
#ifndef PIN_SPI_SS
#ifdef SS
#define PIN_SPI_SS SS
#else
#define PIN_SPI_SS 10u
#endif
#endif
#endif

namespace bridge {
namespace config {

static_assert(RX_BUFFER_SIZE > 0);

// Canonical raw ADC scale of the selected Arduino core. PWM duty is
// deliberately separate: pw_analog::AnalogInput models ADC acquisition, not PWM
// output.
#if defined(ARDUINO_ARCH_ESP32)
inline constexpr int32_t ADC_MAX_SAMPLE = 4095;
#else
inline constexpr int32_t ADC_MAX_SAMPLE = 1023;
#endif

// Pin counts come from the selected Arduino core.
#if !defined(NUM_DIGITAL_PINS) || !defined(NUM_ANALOG_INPUTS)
#error "The Arduino core must define NUM_DIGITAL_PINS and NUM_ANALOG_INPUTS"
#endif
#if !defined(PIN_SPI_SS) || !defined(PIN_SPI_MOSI) ||  \
    !defined(PIN_SPI_MISO) || !defined(PIN_SPI_SCK) || \
    !defined(PIN_WIRE_SDA) || !defined(PIN_WIRE_SCL)
#error "The Arduino core must define native SPI and I2C pin identifiers"
#endif
static_assert(NUM_DIGITAL_PINS <= UINT8_MAX);
static_assert(NUM_ANALOG_INPUTS <= UINT8_MAX);
#if defined(ARDUINO_ARCH_SAMD) && defined(PINS_COUNT)
static_assert(PINS_COUNT <= UINT8_MAX);
static_assert(PIN_SPI_SS < PINS_COUNT);
static_assert(PIN_SPI_MOSI < PINS_COUNT);
static_assert(PIN_SPI_MISO < PINS_COUNT);
static_assert(PIN_SPI_SCK < PINS_COUNT);
static_assert(PIN_WIRE_SDA < PINS_COUNT);
static_assert(PIN_WIRE_SCL < PINS_COUNT);
#else
static_assert(PIN_SPI_SS < NUM_DIGITAL_PINS);
static_assert(PIN_SPI_MOSI < NUM_DIGITAL_PINS);
static_assert(PIN_SPI_MISO < NUM_DIGITAL_PINS);
static_assert(PIN_SPI_SCK < NUM_DIGITAL_PINS);
static_assert(PIN_WIRE_SDA < NUM_DIGITAL_PINS);
static_assert(PIN_WIRE_SCL < NUM_DIGITAL_PINS);
#endif
inline constexpr bool SAFE_START_PINS_ENABLED = true;
inline constexpr bool ENABLE_WATCHDOG = true;

// [SIL-2] Maximum time to wait for Linux handshake before entering safe state.
inline constexpr uint32_t SYNC_TIMEOUT_MS = rpc::SYNC_TIMEOUT_MS;

#ifndef MAILBOX_QUEUE_CAPACITY
#define MAILBOX_QUEUE_CAPACITY bridge::config::MAX_MAILBOX_QUEUE_SIZE
#endif

// --- Feature Flags (Manual overrides via build system) ---
#ifndef BRIDGE_ENABLE_CONSOLE
#define BRIDGE_ENABLE_CONSOLE 1
#endif
#ifndef BRIDGE_ENABLE_DATASTORE
#define BRIDGE_ENABLE_DATASTORE 1
#endif
#ifndef BRIDGE_ENABLE_MAILBOX
#define BRIDGE_ENABLE_MAILBOX 1
#endif
#ifndef BRIDGE_ENABLE_FILESYSTEM
#define BRIDGE_ENABLE_FILESYSTEM 1
#endif
#ifndef BRIDGE_ENABLE_PROCESS
#define BRIDGE_ENABLE_PROCESS 1
#endif
#ifndef BRIDGE_ENABLE_SPI
#define BRIDGE_ENABLE_SPI 1
#endif
// Handshake v2 (ADR-0005): on AVR the last bytes of the internal EEPROM hold
// two 8-byte copies of the persistent link boot epoch, so the MCU nonce never
// repeats across reboots. They are excluded from the pw_transfer EEPROM
// resource.
inline constexpr size_t LINK_EPOCH_EEPROM_RESERVED_BYTES = 16U;

// Upstream pw_transfer is the sole MCU file-transfer protocol. Its
// cooperative AVR execution model is an implementation detail, not a feature
// toggle; the transfer service is always part of the firmware.

inline constexpr bool ENABLE_CONSOLE = BRIDGE_ENABLE_CONSOLE;
inline constexpr bool ENABLE_DATASTORE = BRIDGE_ENABLE_DATASTORE;
inline constexpr bool ENABLE_MAILBOX = BRIDGE_ENABLE_MAILBOX;
inline constexpr bool ENABLE_FILESYSTEM = BRIDGE_ENABLE_FILESYSTEM;
inline constexpr bool ENABLE_PROCESS = BRIDGE_ENABLE_PROCESS;
inline constexpr bool ENABLE_SPI = BRIDGE_ENABLE_SPI;

// Cryptographic Power-On Self-Tests for SHA-256, HMAC, and AEAD.
// Enabled by default. Set to 0 for flash-constrained targets (e.g. ATmega328P).
#ifndef BRIDGE_ENABLE_POST_TESTS
#define BRIDGE_ENABLE_POST_TESTS 1
#endif

}  // namespace config

namespace scheduler {
enum TimerId : uint8_t {
  TIMER_BAUDRATE_CHANGE = 0,
  TIMER_BOOTLOADER_DELAY = 1,
  TIMER_HANDSHAKE_TIMEOUT = 2,
  NUMBER_OF_TIMERS = 3
};
}  // namespace scheduler
}  // namespace bridge

#endif
