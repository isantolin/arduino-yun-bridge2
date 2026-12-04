#include "hal/hal.h"

namespace bridge::hal {

uint8_t digitalPinCount() { return NUM_DIGITAL_PINS + NUM_ANALOG_INPUTS; }
bool isValidDigitalPin(uint32_t pin) { return pin < NUM_DIGITAL_PINS + NUM_ANALOG_INPUTS; }
bool isValidDigitalOutputPin(uint32_t pin) { return isValidDigitalPin(pin); }

pw::Status configureDigitalInput(uint8_t pin, bool pullup) {
  pinMode(pin, pullup ? INPUT_PULLUP : INPUT);
  return pw::OkStatus();
}

pw::Status configureDigitalOutput(uint8_t pin, bool active) {
  digitalWrite(pin, active ? HIGH : LOW);
  pinMode(pin, OUTPUT);
  return pw::OkStatus();
}

pw::Status readDigital(uint8_t pin, bool& active, bool configure_input,
                       bool pullup) {
  if (configure_input) pinMode(pin, pullup ? INPUT_PULLUP : INPUT);
  active = digitalRead(pin) == HIGH;
  return pw::OkStatus();
}

pw::Status readAnalog(uint8_t pin, uint16_t& sample) {
  sample = static_cast<uint16_t>(analogRead(pin));
  return pw::OkStatus();
}

}  // namespace bridge::hal
