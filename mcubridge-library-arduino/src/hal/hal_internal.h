#pragma once

#include "hal.h"

namespace bridge::hal::platform {

uint8_t rpcArch();
bool isValidDigitalPin(uint32_t pin);
bool isValidDigitalOutputPin(uint32_t pin);
bool isReservedSerialPin(uint32_t pin);
bool configureDigitalPin(uint8_t pin, bool output, bool initial_high, bool pullup);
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

namespace bridge::hal::internal {

// One bounded SRAM scratch algorithm shared by the non-AVR platform adapters.
// Host-only fault flags inject corruption into its primary/complement passes.
bool run_sram_scratch_probe(bool corrupt_primary, bool corrupt_complement);

// Production implementation shared by the default HAL entry point and
// host-only test overrides.
bool run_power_on_self_tests_impl();

// Shared counter-based nonce derivation used by AVR, SAMD, host, and tests.
bool fillCounterNonce(pw::span<const uint8_t> secret,
                      uint64_t boot_epoch,
                      uint64_t& handshake_counter,
                      pw::span<uint8_t> out);

}  // namespace bridge::hal::internal
