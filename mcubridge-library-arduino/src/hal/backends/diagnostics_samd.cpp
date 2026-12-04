#include "hal/hal.h"

namespace bridge::hal {
void installPanicHook(void (*)) {}
void setLogSink(Stream*) {}
}  // namespace bridge::hal
