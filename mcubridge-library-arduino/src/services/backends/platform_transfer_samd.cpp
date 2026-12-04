#include "services/PlatformTransfer.h"

namespace bridge::services {

bool registerPlatformTransferHandler(pw::transfer::TransferService&,
                                     pw::transfer::TransferThread&) {
  return true;
}

void unregisterPlatformTransferHandler(
    const pw::transfer::TransferService&) {}

}  // namespace bridge::services
