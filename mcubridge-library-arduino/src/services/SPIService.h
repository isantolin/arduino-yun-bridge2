#ifndef BRIDGE_SPI_SERVICE_H
#define BRIDGE_SPI_SERVICE_H

#include "Bridge.h"

#if BRIDGE_ENABLE_SPI

#include <SPI.h>
#include <pw_span/span.h>
#if !defined(BRIDGE_PLATFORM_SAMD)
#include <pw_spi_avr/initiator.h>
#endif

#include "protocol/mcu_wire.pb.h"

class SPIServiceClass : public bridge::BridgeObserver {
 public:
  SPIServiceClass() = default;

  void begin();
  void end();
  pw::Status setConfig(const rpc_pb_SpiConfig& config);
  pw::Status transfer(pw::span<uint8_t> buffer);

  void onLost() override { end(); }

 private:
  pw::spi::ArduinoInitiator _initiator;
};

using SPIServiceType = SPIServiceClass;
extern SPIServiceType SPIService;

#endif  // BRIDGE_ENABLE_SPI
#endif  // BRIDGE_SPI_SERVICE_H
