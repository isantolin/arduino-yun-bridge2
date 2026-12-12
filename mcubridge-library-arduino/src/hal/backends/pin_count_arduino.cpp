#include <Arduino.h>

#if defined(ARDUINO_ARCH_AVR)
#include <pw_platform_avr/platform.h>
#endif
#include "hal/hal.h"

namespace bridge::hal {
uint8_t digitalPinCount() {
#if defined(ARDUINO_ARCH_AVR)
  return pw::platform::avr::DigitalPinCount();
#elif defined(ARDUINO_ARCH_SAMD)
  // Arduino Zero exposes pins 0-24 on its headers. The remaining core pin
  // indices are onboard EDBG/USB signals and are not Bridge GPIO resources.
  return static_cast<uint8_t>(PIN_SPI_SS + 1U);
#else
  return NUM_DIGITAL_PINS;
#endif
}
}  // namespace bridge::hal
