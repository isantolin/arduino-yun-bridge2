#include "hal/hal.h"

#include <pw_digital_io_avr/digital_io.h>
#include <pw_analog_avr/analog_input.h>
#include <pw_chrono/system_clock.h>
#include "config/bridge_config.h"
#include "ArchTraits.h"

namespace bridge::hal {

uint8_t digitalPinCount() { return NUM_DIGITAL_PINS; }
bool isValidDigitalPin(uint32_t pin) { return pin < NUM_DIGITAL_PINS; }
bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }

pw::Status configureDigitalInput(uint8_t pin, bool pullup) {
  pw::digital_io::ArduinoDigitalIn input(pin, pullup);
  return input.Enable();
}

pw::Status configureDigitalOutput(uint8_t pin, bool active) {
  pw::digital_io::ArduinoDigitalOut output(
      pin, active ? pw::digital_io::State::kActive
                  : pw::digital_io::State::kInactive);
  return output.Enable();
}

pw::Status readDigital(uint8_t pin, bool& active, bool configure_input,
                       bool pullup) {
  if (configure_input) {
    pw::digital_io::ArduinoDigitalIn input(pin, pullup);
    const pw::Status enabled = input.Enable();
    if (!enabled.ok()) return enabled;
    const auto state = input.GetState();
    if (!state.ok()) return state.status();
    active = state.value() == pw::digital_io::State::kActive;
    return pw::OkStatus();
  }
  pw::digital_io::ArduinoDigitalInOut input(
      pin, false, pw::digital_io::State::kInactive, false);
  const pw::Status enabled = input.Enable();
  if (!enabled.ok()) return enabled;
  const auto state = input.GetState();
  if (!state.ok()) return state.status();
  active = state.value() == pw::digital_io::State::kActive;
  return pw::OkStatus();
}

pw::Status readAnalog(uint8_t pin, uint16_t& sample) {
  pw::analog::ArduinoAnalogInput input(pin, bridge::config::ADC_MAX_SAMPLE);
  const auto result =
      input.TryReadUntil(pw::chrono::SystemClock::time_point::max());
  if (!result.ok()) return result.status();
  sample = static_cast<uint16_t>(result.value());
  return pw::OkStatus();
}

}  // namespace bridge::hal
