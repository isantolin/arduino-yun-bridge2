#include "hal/hal.h"

#if defined(ARDUINO_ARCH_AVR)

#include <pw_assert_avr/assert_avr.h>
#include <pw_log_avr/log_avr.h>

namespace bridge::hal {
void installPanicHook(void (*hook)(int)) { pw_assert_avr_SetPanicHook(hook); }
void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }
}  // namespace bridge::hal

#endif  // defined(ARDUINO_ARCH_AVR)
