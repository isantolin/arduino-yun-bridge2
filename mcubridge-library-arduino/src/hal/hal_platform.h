#ifndef BRIDGE_HAL_PLATFORM_H
#define BRIDGE_HAL_PLATFORM_H

#include <pw_bytes/span.h>
#include <stdint.h>

#include "hal.h"

namespace bridge::hal::platform {

uint8_t rpcArch();
uint32_t nowMicros();
void delayMilliseconds(uint32_t milliseconds);
void writePwm(uint8_t pin, uint8_t duty);
bool isValidDigitalPin(uint32_t pin);
bool isValidDigitalOutputPin(uint32_t pin);
bool isReservedSerialPin(uint32_t pin);
// Configure a pin in its fail-safe state using the selected platform backend.
void configureDigitalPin(uint8_t pin, bool output, bool initial_high, bool pullup);
bool hasPhysicalEeprom();
void watchdogKick();
uint32_t getFreeMemory();
void initStackCanary();
bool checkStackBoundary();
StackWatermark getStackWatermark();
bool runSramScratchProbe();
void initWatchdog();
uint64_t linkBootEpoch();
bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out);
void fillBoardName(rpc_pb_Capabilities& caps);
bool hasHardwareSerial1();
[[noreturn]] void enterBootloader();

}  // namespace bridge::hal::platform

#endif  // BRIDGE_HAL_PLATFORM_H
