#include "hal/hal.h"

#if defined(ARDUINO_ARCH_AVR)

#include <pw_assert_avr/assert_avr.h>
#include <pw_log_avr/log_avr.h>

namespace bridge::hal {
void installPanicHook(void (*hook)(int)) { pw_assert_avr_SetPanicHook(hook); }
void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }
}  // namespace bridge::hal

#if !defined(MCUBRIDGE_BAZEL_BUILD)
#if __has_include("pw_peripheral_backends/initiator.cpp")
#include <SPI.h>

#include "pw_peripheral_backends/initiator.cpp"
#endif
#if __has_include("pw_peripheral_backends/digital_io.cpp")
#include "pw_peripheral_backends/digital_io.cpp"
#endif
#if __has_include("pw_peripheral_backends/platform_avr.cpp")
#include "pw_peripheral_backends/platform_avr.cpp"
#endif
#endif

#endif  // defined(ARDUINO_ARCH_AVR)
