#include "services/PlatformTransfer.h"

#include "services/EepromTransfer.h"

namespace bridge::services {

bool registerPlatformTransferHandler(pw::transfer::TransferService& service,
                                     pw::transfer::TransferThread& thread) {
  return registerEepromTransferHandler(service, thread);
}

void unregisterPlatformTransferHandler(
    const pw::transfer::TransferService& service) {
  unregisterEepromTransferHandler(service);
}

}  // namespace bridge::services
