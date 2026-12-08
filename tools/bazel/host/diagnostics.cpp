#include "hal/hal.h"

#include <pw_log_avr/log_avr.h>

namespace bridge::hal {
void installPanicHook(void (*)(int)) {}
void setLogSink(LogSink sink) { pw_log_avr_SetLogSink(sink); }
}  // namespace bridge::hal
