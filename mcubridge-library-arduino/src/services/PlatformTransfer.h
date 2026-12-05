#pragma once

#include <pw_transfer/transfer.h>
#include <pw_transfer/transfer_thread.h>

namespace bridge::services {

bool registerPlatformTransferHandler(pw::transfer::TransferService& service,
                                     pw::transfer::TransferThread& thread);
void unregisterPlatformTransferHandler(
    const pw::transfer::TransferService& service);

}  // namespace bridge::services
