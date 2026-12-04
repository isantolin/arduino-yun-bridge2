#include "hal/hal.h"

#include <pw_assert_avr/assert_avr.h>
#include <pw_log_avr/log_avr.h>

namespace bridge::hal {
void installPanicHook(void (*hook)(int)) { pw_assert_avr_SetPanicHook(hook); }
void setLogSink(Stream* stream) { pw_log_avr_SetLogSink(stream); }
}  // namespace bridge::hal
