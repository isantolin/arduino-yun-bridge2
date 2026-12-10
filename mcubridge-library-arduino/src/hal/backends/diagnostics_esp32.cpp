#include "hal/hal.h"

#if defined(ARDUINO_ARCH_ESP32)

#include "pw_assert_nano_esp32.h"
#include "pw_log_avr/log_avr.h"

namespace {

void (*g_panic_hook)(int) = nullptr;

void InvokePanicHook() {
  if (g_panic_hook != nullptr) {
    g_panic_hook(0);
  }
}

}  // namespace

namespace bridge::hal {

void installPanicHook(void (*hook)(int)) {
  g_panic_hook = hook;
  pw_assert_nano_esp32_SetPanicHook(InvokePanicHook);
}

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
#endif

#endif  // defined(ARDUINO_ARCH_ESP32)
