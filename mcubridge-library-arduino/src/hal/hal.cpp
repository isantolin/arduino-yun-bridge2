#include "hal.h"

#include <pw_digital_io_avr/digital_io.h>

#include <string_view>

#include "config/bridge_config.h"
#include "hal_internal.h"
#include "hal_platform.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

namespace bridge::hal {

uint32_t nowMicros() { return platform::nowMicros(); }

void delayMilliseconds(uint32_t milliseconds) {
  platform::delayMilliseconds(milliseconds);
}

void writePwm(uint8_t pin, uint8_t duty) { platform::writePwm(pin, duty); }

bool isValidDigitalPin(uint32_t pin) {
  return platform::isValidDigitalPin(pin);
}

bool isValidDigitalOutputPin(uint32_t pin) {
  return platform::isValidDigitalOutputPin(pin);
}

bool isReservedSerialPin(uint32_t pin) {
  return platform::isReservedSerialPin(pin);
}

void forceSafeState() {
  const uint8_t pin_count = digitalPinCount();
  for (uint8_t pin = 0; pin < pin_count; ++pin) {
    if (!isValidDigitalPin(pin)) continue;
    if (pin == PIN_SPI_SS) {
      pw::digital_io::ArduinoDigitalOut output(pin,
                                               pw::digital_io::State::kActive);
      (void)output.Enable();
    } else if (pin == PIN_SPI_SCK || pin == PIN_SPI_MOSI) {
      pw::digital_io::ArduinoDigitalOut output(
          pin, pw::digital_io::State::kInactive);
      (void)output.Enable();
    } else if (pin == PIN_SPI_MISO) {
      pw::digital_io::ArduinoDigitalIn input(pin, false);
      (void)input.Enable();
    } else if (pin == PIN_WIRE_SDA || pin == PIN_WIRE_SCL) {
      pw::digital_io::ArduinoDigitalIn input(pin, true);
      (void)input.Enable();
    } else if (isReservedSerialPin(pin)) {
      continue;
    } else if (bridge::config::SAFE_START_PINS_ENABLED &&
               isValidDigitalOutputPin(pin)) {
      pw::digital_io::ArduinoDigitalOut output(
          pin, pw::digital_io::State::kInactive);
      (void)output.Enable();
    } else {
      pw::digital_io::ArduinoDigitalIn input(pin, true);
      (void)input.Enable();
    }
  }
}

void watchdog_kick() {
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    platform::watchdogKick();
  }
}

uint32_t getFreeMemory() { return platform::getFreeMemory(); }

static volatile uint32_t s_stack_canary = STACK_CANARY_VALUE;

void initStackCanary() {
  platform::initStackCanary();
  s_stack_canary = STACK_CANARY_VALUE;
}

bool checkStackOverflow() {
  return s_stack_canary == STACK_CANARY_VALUE &&
         platform::checkStackBoundary() &&
         (getFreeMemory() >= MIN_STACK_MARGIN_BYTES);
}

StackWatermark getStackWatermark() { return platform::getStackWatermark(); }

namespace internal {
bool run_power_on_self_tests_impl() {
  initStackCanary();

  // Avoid running stack-consuming diagnostics when the initial stack margin
  // or sentinel is already invalid.
  if (!checkStackOverflow()) return false;

  const bool sram_probe_ok = platform::runSramScratchProbe();
#if BRIDGE_ENABLE_POST_TESTS
  const bool crypto_ok = rpc::security::run_cryptographic_self_tests();
#else
  constexpr bool crypto_ok = true;
#endif

  // Recheck after the largest diagnostic frames have returned.
  const bool stack_ok = checkStackOverflow();
  return sram_probe_ok && crypto_ok && stack_ok;
}
}  // namespace internal

void init() {
  forceSafeState();
  initStackCanary();
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    platform::initWatchdog();
  }
}

uint64_t linkBootEpoch() { return platform::linkBootEpoch(); }

bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  return platform::fillLinkNonce(secret, out);
}

__attribute__((weak)) bool hasSD() { return false; }

__attribute__((weak)) pw::Status removeFile(std::string_view) {
  return pw::Status::Unimplemented();
}

void applySafetyPin(uint8_t pin, SafetyPinState state) {
  if (!isValidDigitalPin(pin)) return;
  if (state == SafetyPinState::SAFE_PIN_LOW ||
      state == SafetyPinState::SAFE_PIN_HIGH) {
    if (!isValidDigitalOutputPin(pin)) return;
    pw::digital_io::ArduinoDigitalOut output(
        pin, state == SafetyPinState::SAFE_PIN_HIGH
                 ? pw::digital_io::State::kActive
                 : pw::digital_io::State::kInactive);
    (void)output.Enable();
  } else {
    pw::digital_io::ArduinoDigitalIn input(
        pin, state == SafetyPinState::SAFE_PIN_INPUT_PULLUP);
    (void)input.Enable();
  }
}

void fillCapabilities(rpc_pb_Capabilities& caps) {
  caps.ver = rpc::PROTOCOL_VERSION;
  caps.arch = platform::rpcArch();
  caps.dig = NUM_DIGITAL_PINS;
  caps.ana = NUM_ANALOG_INPUTS;
  caps.watchdog = bridge::config::ENABLE_WATCHDOG;
  platform::fillBoardName(caps);

#if defined(BRIDGE_ENABLE_DEBUG_FRAMES)
  caps.debug_frames = true;
#endif
#if defined(BRIDGE_ENABLE_DEBUG_IO)
  caps.debug_io = true;
#endif
  // Report the physical board capability only. This does not expose an
  // application-storage API or a pw_transfer resource.
  caps.eeprom = platform::hasPhysicalEeprom();
#if defined(BRIDGE_ENABLE_DAC)
  caps.dac = true;
#endif
  caps.hw_serial1 = platform::hasHardwareSerial1();
#if defined(BRIDGE_ENABLE_FPU)
  caps.fpu = true;
#endif
#if defined(BRIDGE_ENABLE_LOGIC_3V3)
  caps.logic_3v3 = true;
#endif
#if defined(BRIDGE_ENABLE_BIG_BUFFER)
  caps.big_buffer = true;
#endif
#if defined(BRIDGE_ENABLE_I2C)
  caps.i2c = (BRIDGE_ENABLE_I2C != 0);
#endif
#if defined(BRIDGE_ENABLE_SPI)
  caps.spi = (BRIDGE_ENABLE_SPI != 0);
#endif
  caps.sd = !!hasSD();
  caps.clock_sync = true;
}

[[noreturn]] void enterBootloader() {
  forceSafeState();
  platform::enterBootloader();
}

}  // namespace bridge::hal
