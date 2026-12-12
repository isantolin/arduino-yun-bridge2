#ifndef BRIDGE_HAL_PLATFORM_H
#define BRIDGE_HAL_PLATFORM_H

#include <pw_bytes/span.h>
#include <stdint.h>

#include "hal.h"

namespace bridge::hal::platform {

uint8_t rpcArch();
bool isValidDigitalPin(uint32_t pin);
bool isValidDigitalOutputPin(uint32_t pin);
bool isReservedSerialPin(uint32_t pin);
bool hasPhysicalEeprom();
void watchdogKick();
uint32_t getFreeMemory();
void initStackCanary();
bool checkStackBoundary();
StackWatermark getStackWatermark();
bool runSramScratchProbe();
void initWatchdog();
bool fillLinkNonce(pw::span<const uint8_t> secret, pw::span<uint8_t> out);
void fillBoardName(rpc_pb_Capabilities& caps);
bool hasHardwareSerial1();
[[noreturn]] void enterBootloader();

}  // namespace bridge::hal::platform

#endif  // BRIDGE_HAL_PLATFORM_H
