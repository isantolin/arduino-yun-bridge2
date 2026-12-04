#include "hal/samd/public_overrides/pw_chrono_backend/system_timer_native.h"

#include <stdint.h>

#if defined(__arm__) || defined(__thumb__)
namespace {
class CriticalSection {
 public:
  CriticalSection() {
    __asm__ volatile("mrs %0, primask\n\tcpsid i"
                     : "=r"(primask_)
                     :
                     : "memory");
  }
  ~CriticalSection() { Release(); }
  explicit operator bool() const { return active_; }
  void Release() {
    if (active_) {
      __asm__ volatile("msr primask, %0" : : "r"(primask_) : "memory");
      active_ = false;
    }
  }

 private:
  uint32_t primask_ = 0U;
  bool active_ = true;
};
}  // namespace
#define PW_CHRONO_TIMER_ATOMIC_BLOCK \
  for (CriticalSection _pw_lock; _pw_lock; _pw_lock.Release())
#else
#define PW_CHRONO_TIMER_ATOMIC_BLOCK \
  for (bool _pw_once = true; _pw_once; _pw_once = false)
#endif

#include "pw_chrono/system_clock.h"

namespace pw::chrono::backend {

static NativeSystemTimer* g_timer_list = nullptr;
static uint32_t g_poll_generation = 0;
static bool g_polling = false;

void RegisterSystemTimer(NativeSystemTimer& timer) {
  PW_CHRONO_TIMER_ATOMIC_BLOCK {
    if (timer.registered) return;
    timer.next = g_timer_list;
    timer.armed = false;
    timer.registered = true;
    timer.last_poll_generation = g_polling ? g_poll_generation : 0U;
    g_timer_list = &timer;
  }
}

void UnregisterSystemTimer(NativeSystemTimer& timer) {
  PW_CHRONO_TIMER_ATOMIC_BLOCK {
    if (!timer.registered) return;
    NativeSystemTimer** current = &g_timer_list;
    while (*current != nullptr && *current != &timer) {
      current = &((*current)->next);
    }
    if (*current == &timer) *current = timer.next;
    timer.next = nullptr;
    timer.armed = false;
    timer.registered = false;
  }
}

void ScheduleSystemTimer(NativeSystemTimer& timer,
                         SystemClock::time_point deadline) {
  PW_CHRONO_TIMER_ATOMIC_BLOCK {
    if (timer.registered) {
      timer.expiry_deadline = deadline;
      timer.armed = true;
      if (g_polling) timer.last_poll_generation = g_poll_generation;
    }
  }
}

void CancelSystemTimer(NativeSystemTimer& timer) {
  PW_CHRONO_TIMER_ATOMIC_BLOCK { timer.armed = false; }
}

}  // namespace pw::chrono::backend

namespace pw::chrono::cooperative {

size_t PollSystemTimers() {
  using pw::chrono::backend::NativeSystemTimer;

  bool recursive_poll = false;
  PW_CHRONO_TIMER_ATOMIC_BLOCK {
    recursive_poll = pw::chrono::backend::g_polling;
    if (!recursive_poll) {
      pw::chrono::backend::g_polling = true;
      ++pw::chrono::backend::g_poll_generation;
      if (pw::chrono::backend::g_poll_generation == 0U) {
        for (NativeSystemTimer* timer = pw::chrono::backend::g_timer_list;
             timer != nullptr; timer = timer->next) {
          timer->last_poll_generation = 0U;
        }
        pw::chrono::backend::g_poll_generation = 1U;
      }
    }
  }
  if (recursive_poll) return 0U;

  size_t callbacks_invoked = 0U;
  for (;;) {
    const auto now = SystemClock::now();
    NativeSystemTimer* expired_timer = nullptr;
    SystemClock::time_point expired_deadline{};

    PW_CHRONO_TIMER_ATOMIC_BLOCK {
      for (NativeSystemTimer* timer = pw::chrono::backend::g_timer_list;
           timer != nullptr; timer = timer->next) {
        if (timer->armed &&
            timer->last_poll_generation !=
                pw::chrono::backend::g_poll_generation &&
            timer->expiry_deadline <= now) {
          timer->armed = false;
          timer->last_poll_generation =
              pw::chrono::backend::g_poll_generation;
          expired_timer = timer;
          expired_deadline = timer->expiry_deadline;
          break;
        }
      }
    }

    if (expired_timer == nullptr) break;
    ++callbacks_invoked;
    expired_timer->user_callback(expired_deadline);
  }

  PW_CHRONO_TIMER_ATOMIC_BLOCK {
    pw::chrono::backend::g_polling = false;
  }
  return callbacks_invoked;
}

}  // namespace pw::chrono::cooperative

#undef PW_CHRONO_TIMER_ATOMIC_BLOCK
