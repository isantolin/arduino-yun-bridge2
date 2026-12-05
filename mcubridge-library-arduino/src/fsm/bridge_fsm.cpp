#include "bridge_fsm.h"

#include "hal/hal.h"

namespace bridge::fsm {

void BridgeFsm::start() {
  state_ = StateId::STARTUP;
  started_ = true;
}

void BridgeFsm::receive(Event event) {
  if (!started_) return;

  StateId next = state_;
  switch (state_) {
    case StateId::STARTUP:
      if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kHandshakeFailed) {
        next = StateId::STARTUP;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      }
      break;

    case StateId::UNSYNCHRONIZED:
      if (event == Event::kHandshakeStart) {
        next = StateId::HANDSHAKE;
      } else if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kHandshakeFailed) {
        next = StateId::STARTUP;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      }
      break;

    case StateId::HANDSHAKE:
      if (event == Event::kHandshakeComplete) {
        next = StateId::SYNCHRONIZED;
      } else if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kHandshakeFailed) {
        next = StateId::STARTUP;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      }
      break;

    case StateId::SYNCHRONIZED:
      if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kHandshakeFailed) {
        next = StateId::STARTUP;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      } else if (event == Event::kEnterBootloader) {
        next = StateId::ENTERING_BOOTLOADER;
      } else if (event == Event::kBaudrateChange) {
        next = StateId::CHANGING_BAUDRATE;
      }
      break;

    case StateId::FAULT:
      if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      }
      break;

    case StateId::ENTERING_BOOTLOADER:
      if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      }
      break;

    case StateId::CHANGING_BAUDRATE:
      if (event == Event::kBaudrateApplied) {
        next = StateId::SYNCHRONIZED;
      } else if (event == Event::kReset) {
        next = StateId::UNSYNCHRONIZED;
      } else if (event == Event::kHandshakeFailed) {
        next = StateId::STARTUP;
      } else if (event == Event::kTimeout) {
        next = StateId::FAULT;
      }
      break;
  }

  if (next == state_) return;
  state_ = next;
  if (state_ == StateId::FAULT ||
      state_ == StateId::ENTERING_BOOTLOADER) {
    bridge::hal::forceSafeState();
  }
}

bool BridgeFsm::isSynchronized() const {
  return started_ &&
         (state_ == StateId::SYNCHRONIZED ||
          state_ == StateId::CHANGING_BAUDRATE);
}

}  // namespace bridge::fsm
