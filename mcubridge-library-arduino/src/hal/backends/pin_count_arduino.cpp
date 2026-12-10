#include <Arduino.h>

#if defined(ARDUINO_ARCH_AVR)
#include <pw_platform_avr/platform.h>
#endif
#include "hal/hal.h"

namespace bridge::hal {
uint8_t digitalPinCount() {
#if defined(ARDUINO_ARCH_AVR)
  return pw::platform::avr::DigitalPinCount();
#else
  return NUM_DIGITAL_PINS;
#endif
}
}  // namespace bridge::hal
