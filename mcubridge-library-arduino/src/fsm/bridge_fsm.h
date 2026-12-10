#ifndef BRIDGE_FSM_H
#define BRIDGE_FSM_H

#include <stdint.h>

namespace bridge::fsm {

enum class StateId : uint8_t {
  STARTUP = 0,
  UNSYNCHRONIZED = 1,
  HANDSHAKE = 2,
  SYNCHRONIZED = 3,
  FAULT = 4,
  ENTERING_BOOTLOADER = 5,
  CHANGING_BAUDRATE = 6,
};

enum class Event : uint8_t {
  kHandshakeStart,
  kHandshakeComplete,
  kHandshakeFailed,
  kTimeout,
  kReset,
  kEnterBootloader,
  kBaudrateChange,
  kBaudrateApplied,
};

// The Bridge protocol has a fixed, small state graph. Keep its transition
// function explicit rather than introducing a generic event/state framework.
class BridgeFsm {
 public:
  void start();
  void receive(Event event);

  bool is_started() const { return started_; }
  bool isSynchronized() const;
  StateId state() const { return state_; }

 private:
  StateId state_ = StateId::STARTUP;
  bool started_ = false;
};

}  // namespace bridge::fsm

#endif
