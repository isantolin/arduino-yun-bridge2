#ifndef BRIDGE_SPI_SERVICE_H
#define BRIDGE_SPI_SERVICE_H

#include "Bridge.h"

#if BRIDGE_ENABLE_SPI

#include <pw_span/span.h>
#include "SPIBackend.h"

#include "protocol/mcu_wire.pb.h"

class SPIServiceClass : public bridge::BridgeObserver {
 public:
  SPIServiceClass();

  void begin();
  void end();
  pw::Status setConfig(const rpc_pb_SpiConfig& config);
  pw::Status transfer(pw::span<uint8_t> buffer);

  void onLost() override { end(); }

 private:
  SPIBackend& _backend;
};

using SPIServiceType = SPIServiceClass;
extern SPIServiceType SPIService;

#endif  // BRIDGE_ENABLE_SPI
#endif  // BRIDGE_SPI_SERVICE_H
