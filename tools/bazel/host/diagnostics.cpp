#include "hal/hal.h"

namespace bridge::hal {
void installPanicHook(void (*)(int)) {}
void setLogSink(LogSink) {}
}  // namespace bridge::hal
