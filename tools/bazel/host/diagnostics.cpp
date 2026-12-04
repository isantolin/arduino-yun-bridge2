#include "hal/hal.h"

namespace bridge::hal {
void installPanicHook(void (*)) {}
void setLogSink(LogSink) {}
}  // namespace bridge::hal
