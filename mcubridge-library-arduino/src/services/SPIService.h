#ifndef BRIDGE_SPI_SERVICE_H
#define BRIDGE_SPI_SERVICE_H

#include "Bridge.h"

#if BRIDGE_ENABLE_SPI

#include <SPI.h>
#undef min
#undef max
#include <pw_span/span.h>
#if !defined(ARDUINO_ARCH_SAMD)
#include <pw_spi_avr/initiator.h>
#endif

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
#if defined(ARDUINO_ARCH_SAMD)
  uint32_t _frequency = 0;
  uint8_t _data_mode = SPI_MODE0;
  uint8_t _bit_order = MSBFIRST;
  bool _initialized = false;
#else
  pw::spi::ArduinoInitiator _initiator;
#endif
};

using SPIServiceType = SPIServiceClass;
extern SPIServiceType SPIService;

#endif  // BRIDGE_ENABLE_SPI
#endif  // BRIDGE_SPI_SERVICE_H
