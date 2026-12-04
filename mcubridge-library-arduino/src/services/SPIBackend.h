#ifndef BRIDGE_SPI_BACKEND_H
#define BRIDGE_SPI_BACKEND_H

#include <pw_span/span.h>
#include <pw_status/status.h>
#include "protocol/mcu_wire.pb.h"

class SPIBackend {
 public:
  virtual ~SPIBackend() = default;
  virtual void begin() = 0;
  virtual void end() = 0;
  virtual pw::Status setConfig(const rpc_pb_SpiConfig& config) = 0;
  virtual pw::Status transfer(pw::span<uint8_t> buffer) = 0;
};

SPIBackend& GetSPIBackend();

#endif  // BRIDGE_SPI_BACKEND_H
