#pragma once

#include <pw_bytes/span.h>
#include <stdint.h>

namespace bridge::hal::internal {

// Encode and derive the shared epoch/counter-based MCU nonce.
bool fillCounterNonce(pw::span<const uint8_t> secret,
                      uint64_t boot_epoch,
                      uint64_t& handshake_counter,
                      pw::span<uint8_t> out);

// One bounded SRAM scratch algorithm shared by the non-AVR platform adapters.
// Host-only fault flags inject corruption into its primary/complement passes.
bool run_sram_scratch_probe(bool corrupt_primary, bool corrupt_complement);

// Production implementation shared by the default HAL entry point and
// host-only test overrides.
bool run_power_on_self_tests_impl();

}  // namespace bridge::hal::internal
