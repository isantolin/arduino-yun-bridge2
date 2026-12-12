#pragma once

#include <stdint.h>

namespace bridge::hal::internal {

struct LinkEpochUpdate {
  uint64_t next;
  bool write_slot_a;
};

// Shared two-copy monotonic epoch policy for AVR EEPROM and SAMD21 NVM.
// UINT64_MAX denotes an erased slot. A completely erased AVR EEPROM is a
// valid first-boot state; two erased SAMD rows indicate loss of persisted
// security state and must fail closed. The older slot is always the one
// overwritten, preserving the newest valid copy across a torn write.
constexpr LinkEpochUpdate next_link_epoch(uint64_t slot_a,
                                          uint64_t slot_b,
                                          bool erased_pair_is_initial) {
  const bool invalid_a = slot_a == UINT64_MAX;
  const bool invalid_b = slot_b == UINT64_MAX;
  if (invalid_a && invalid_b && !erased_pair_is_initial) {
    return {0U, false};
  }
  if (invalid_a) slot_a = 0U;
  if (invalid_b) slot_b = 0U;
  const uint64_t current = slot_a > slot_b ? slot_a : slot_b;
  if (current >= UINT64_MAX - 1U) return {0U, false};
  return {current + 1U, slot_a <= slot_b};
}

static_assert(next_link_epoch(0U, 0U, false).next == 1U);
static_assert(next_link_epoch(UINT64_MAX, UINT64_MAX, true).next == 1U);
static_assert(next_link_epoch(UINT64_MAX, 7U, false).next == 8U);
static_assert(next_link_epoch(UINT64_MAX, UINT64_MAX, false).next == 0U);
static_assert(next_link_epoch(UINT64_MAX - 1U, 0U, false).next == 0U);

bool run_power_on_self_tests_impl();

}  // namespace bridge::hal::internal
