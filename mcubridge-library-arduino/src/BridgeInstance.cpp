// [SIL-2] Default global Bridge instance for production firmware.
// Excluded from host test builds, which substitute bridge_test_global.cpp.
#include "Bridge.h"

#if defined(BRIDGE_QEMU_UART0)
#  if !defined(ARDUINO_ARCH_ESP32)
#    error "BRIDGE_QEMU_UART0 is only valid for the ESP32-S3 QEMU target"
#  endif
// QEMU exposes the ESP32-S3 UART0 peripheral as its uart0 PTY. Keep the
// physical Nano ESP32 build on its normal Arduino Serial/USB CDC selection.
BridgeClass Bridge(Serial0);
#elif defined(SERIAL_PORT_LINUXBRIDGE)
BridgeClass Bridge(SERIAL_PORT_LINUXBRIDGE);
#elif defined(SERIAL_PORT_HARDWARE)
BridgeClass Bridge(SERIAL_PORT_HARDWARE);
#else
BridgeClass Bridge(Serial);
#endif
