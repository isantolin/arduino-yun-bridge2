#pragma once

#include <stdint.h>

#include "pw_chrono/system_clock.h"
#include "pw_function/function.h"

namespace pw::chrono::backend {

struct NativeSystemTimer {
  NativeSystemTimer* next = nullptr;
  SystemClock::time_point expiry_deadline{};
  pw::Function<void(SystemClock::time_point)> user_callback{};
  uint32_t last_poll_generation = 0;
  bool armed = false;
  bool registered = false;
};

using NativeSystemTimerHandle = NativeSystemTimer&;

void RegisterSystemTimer(NativeSystemTimer& timer);
void UnregisterSystemTimer(NativeSystemTimer& timer);
void ScheduleSystemTimer(NativeSystemTimer& timer,
                         SystemClock::time_point deadline);
void CancelSystemTimer(NativeSystemTimer& timer);

}  // namespace pw::chrono::backend
