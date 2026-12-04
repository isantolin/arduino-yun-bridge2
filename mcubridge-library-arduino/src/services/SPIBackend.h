#ifndef BRIDGE_SPI_BACKEND_H
#define BRIDGE_SPI_BACKEND_H

#include <pw_span/span.h>
#include <pw_status/status.h>
#include "protocol/mcu_wire.pb.h"

namespace bridge::spi::backend {

void begin();
void end();
pw::Status setConfig(const rpc_pb_SpiConfig& config);
pw::Status transfer(pw::span<uint8_t> buffer);

}  // namespace bridge::spi::backend

#endif  // BRIDGE_SPI_BACKEND_H
