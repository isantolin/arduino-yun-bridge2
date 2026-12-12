#include "hal/hal_platform.h"

#if !defined(ARDUINO_ARCH_AVR)

#include <Arduino.h>

namespace bridge::hal::platform {

uint32_t nowMicros() { return static_cast<uint32_t>(::micros()); }

void delayMilliseconds(uint32_t milliseconds) { ::delay(milliseconds); }

void writePwm(uint8_t pin, uint8_t duty) {
  ::analogWrite(pin, static_cast<int>(duty));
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

}  // namespace bridge::hal::platform

#endif  // !defined(ARDUINO_ARCH_AVR)
