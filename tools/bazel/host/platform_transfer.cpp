#include "services/PlatformTransfer.h"

namespace bridge::services {

// The cloud-visible EEPROM transfer resource is an AVR-specific contract.
// Host and ESP32 builds have no matching resource; return success without
// registering one so the shared pw_transfer service can still host the
// independent FileSystem upload handler.
bool registerPlatformTransferHandler(pw::transfer::TransferService& service,
                                     pw::transfer::TransferThread& thread) {
  (void)service;
  (void)thread;
  return true;
}

void unregisterPlatformTransferHandler(
    const pw::transfer::TransferService& service) {
  (void)service;
}

}  // namespace bridge::services
