#include <Arduino.h>
#include "hal/hal.h"

namespace bridge::hal {
uint8_t digitalPinCount() { return NUM_DIGITAL_PINS + NUM_ANALOG_INPUTS; }
}  // namespace bridge::hal
