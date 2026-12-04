#include "pw_chrono/system_clock.h"

#include <stdint.h>

extern "C" unsigned long millis(void);

namespace pw::chrono::backend {
namespace {

class InterruptGuard {
 public:
  InterruptGuard() {
    __asm__ volatile("mrs %0, primask\n\tcpsid i"
                     : "=r"(primask_)
                     :
                     : "memory");
  }
  ~InterruptGuard() {
    __asm__ volatile("msr primask, %0" : : "r"(primask_) : "memory");
  }
  InterruptGuard(const InterruptGuard&) = delete;
  InterruptGuard& operator=(const InterruptGuard&) = delete;

 private:
  uint32_t primask_ = 0U;
};

uint32_t g_last_millis = 0U;
uint32_t g_overflow_count = 0U;

}  // namespace

int64_t GetSystemClockTickCount() {
  InterruptGuard guard;
  const uint32_t now_ms = static_cast<uint32_t>(millis());
  if (now_ms < g_last_millis) ++g_overflow_count;
  g_last_millis = now_ms;
  return static_cast<int64_t>((static_cast<uint64_t>(g_overflow_count) << 32U) |
                              static_cast<uint64_t>(now_ms));
}

}  // namespace pw::chrono::backend
