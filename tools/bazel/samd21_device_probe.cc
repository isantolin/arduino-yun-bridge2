#include <cstdint>

#include "samd21.h"

#if !defined(__SAMD21G18A__)
#error "SAMD21G18A device selection must come from the pinned CMSIS target"
#endif

#if !defined(__ARM_ARCH_6M__) || !defined(__thumb__)
#error "SAMD21 CMSIS headers must compile for ARMv6-M Thumb"
#endif

static_assert(sizeof(void*) == 4, "SAMD21 requires a 32-bit ABI");
static_assert(__CM0PLUS_CMSIS_VERSION != 0,
              "Cortex-M0+ CMSIS core definitions must be available");
static_assert(__NVIC_PRIO_BITS == 2,
              "SAMD21 Cortex-M0+ interrupt priority layout mismatch");

extern "C" std::uint32_t mcubridge_samd21_device_probe() {
  return static_cast<std::uint32_t>(__CM0PLUS_CMSIS_VERSION) +
         static_cast<std::uint32_t>(__NVIC_PRIO_BITS);
}
