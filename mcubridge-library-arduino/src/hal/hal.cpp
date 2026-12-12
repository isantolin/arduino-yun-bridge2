#include "hal.h"

#include <pw_digital_io_avr/digital_io.h>
#include <pw_bytes/endian.h>

#include <array>
#include <cstddef>
#include <string_view>

#include "config/bridge_config.h"
#include "hal_internal.h"
#include "hal_platform.h"
#include "protocol/rpc_protocol.h"
#include "security/security.h"

namespace bridge::hal {

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
}

bool isValidDigitalPin(uint32_t pin) {
  return platform::isValidDigitalPin(pin);
}

bool isValidDigitalOutputPin(uint32_t pin) {
  return platform::isValidDigitalOutputPin(pin);
}

bool isReservedSerialPin(uint32_t pin) {
  return platform::isReservedSerialPin(pin);
}

namespace {

bool configureSafetyPin(uint8_t pin, SafetyPinState state) {
  if (state == SafetyPinState::SAFE_PIN_LOW ||
      state == SafetyPinState::SAFE_PIN_HIGH) {
    pw::digital_io::ArduinoDigitalOut output(
        pin, state == SafetyPinState::SAFE_PIN_HIGH
                 ? pw::digital_io::State::kActive
                 : pw::digital_io::State::kInactive);
    return output.Enable().ok();
  }
  if (state == SafetyPinState::SAFE_PIN_INPUT ||
      state == SafetyPinState::SAFE_PIN_INPUT_PULLUP) {
    pw::digital_io::ArduinoDigitalIn input(
        pin, state == SafetyPinState::SAFE_PIN_INPUT_PULLUP);
    return input.Enable().ok();
  }
  return false;
}

}  // namespace

bool applyDefaultSafetyPinState(uint8_t pin, SafetyPinState& applied_state) {
  if (!isValidDigitalPin(pin)) return false;

  bool output_capability_checked = false;
  // Bus pins take precedence over the supervisor UART reservation.
  if (pin == PIN_SPI_SS) {
    applied_state = SafetyPinState::SAFE_PIN_HIGH;
  } else if (pin == PIN_SPI_SCK || pin == PIN_SPI_MOSI) {
    applied_state = SafetyPinState::SAFE_PIN_LOW;
  } else if (pin == PIN_SPI_MISO) {
    applied_state = SafetyPinState::SAFE_PIN_INPUT;
  } else if (pin == PIN_WIRE_SDA || pin == PIN_WIRE_SCL) {
    applied_state = SafetyPinState::SAFE_PIN_INPUT_PULLUP;
  } else if (isReservedSerialPin(pin)) {
    return false;
  } else if (bridge::config::SAFE_START_PINS_ENABLED) {
    output_capability_checked = true;
    applied_state = isValidDigitalOutputPin(pin)
                        ? SafetyPinState::SAFE_PIN_LOW
                        : SafetyPinState::SAFE_PIN_INPUT_PULLUP;
  } else {
    applied_state = SafetyPinState::SAFE_PIN_INPUT_PULLUP;
  }

  const bool requests_output =
      applied_state == SafetyPinState::SAFE_PIN_LOW ||
      applied_state == SafetyPinState::SAFE_PIN_HIGH;
  if (requests_output && !output_capability_checked &&
      !isValidDigitalOutputPin(pin)) {
    return false;
  }
  return configureSafetyPin(pin, applied_state);
}

void forceSafeState() {
  const uint8_t pin_count = digitalPinCount();
  for (uint8_t pin = 0; pin < pin_count; ++pin) {
    SafetyPinState state;
    (void)applyDefaultSafetyPinState(pin, state);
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
bool fillCounterNonce(pw::span<const uint8_t> secret,
                      uint64_t boot_epoch,
                      uint64_t& handshake_counter,
                      pw::span<uint8_t> out) {
  if (out.size() != rpc::RPC_HANDSHAKE_NONCE_LENGTH) return false;
  static_assert(rpc::RPC_HANDSHAKE_NONCE_LENGTH == sizeof(uint64_t) * 2U);

  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> counter_block{};
  const uint64_t counter = handshake_counter++;
  pw::bytes::CopyInOrder(pw::endian::big, boot_epoch, counter_block.data());
  pw::bytes::CopyInOrder(pw::endian::big, counter,
                         counter_block.data() + sizeof(uint64_t));
  return rpc::security::derive_mcu_nonce(
      secret,
      pw::span<const uint8_t>(counter_block.data(), counter_block.size()), out);
}

bool run_sram_scratch_probe(bool corrupt_primary, bool corrupt_complement) {
  constexpr std::size_t kScratchSize = 32U;
  volatile uint8_t scratch[kScratchSize];
  constexpr uint8_t patterns[] = {0x00U, 0xFFU, 0x55U, 0xAAU};

  for (uint8_t pattern : patterns) {
    for (std::size_t i = 0; i < kScratchSize; ++i) {
      scratch[i] = static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
    }
    if (corrupt_primary) {
      scratch[0] = static_cast<uint8_t>(scratch[0] ^ 1U);
      corrupt_primary = false;
    }
    for (std::size_t i = 0; i < kScratchSize; ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(pattern ^ static_cast<uint8_t>(i));
      if (scratch[i] != expected) return false;
    }

    const uint8_t inverse = static_cast<uint8_t>(~pattern);
    for (std::size_t i = 0; i < kScratchSize; ++i) {
      scratch[i] = static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
    }
    if (corrupt_complement) {
      scratch[0] = static_cast<uint8_t>(scratch[0] ^ 1U);
      corrupt_complement = false;
    }
    for (std::size_t i = 0; i < kScratchSize; ++i) {
      const uint8_t expected =
          static_cast<uint8_t>(inverse ^ static_cast<uint8_t>(i));
      if (scratch[i] != expected) return false;
    }
  }
  return true;
}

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

__attribute__((weak)) bool run_power_on_self_tests() {
  return internal::run_power_on_self_tests_impl();
}

void init() {
  initStackCanary();
  if constexpr (bridge::config::ENABLE_WATCHDOG) {
    platform::initWatchdog();
  }
}

bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out) {
  return platform::fillLinkNonce(secret, out);
}

__attribute__((weak)) bool hasSD() { return false; }

__attribute__((weak)) pw::Status removeFile(std::string_view) {
  return pw::Status::Unimplemented();
}

bool applySafetyPin(uint8_t pin, SafetyPinState state) {
  if (!isValidDigitalPin(pin)) return false;
  if ((state == SafetyPinState::SAFE_PIN_LOW ||
       state == SafetyPinState::SAFE_PIN_HIGH) &&
      !isValidDigitalOutputPin(pin)) {
    return false;
  }
  return configureSafetyPin(pin, state);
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
