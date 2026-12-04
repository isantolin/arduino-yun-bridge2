#ifndef ETL_FORCE_STD_INITIALIZER_LIST
#define ETL_FORCE_STD_INITIALIZER_LIST
#endif
#include "SPIService.h"

#if BRIDGE_ENABLE_SPI
void SPIServiceClass::begin() { bridge::spi::backend::begin(); }
void SPIServiceClass::end() { bridge::spi::backend::end(); }

pw::Status SPIServiceClass::setConfig(const rpc_pb_SpiConfig& config) {
  return bridge::spi::backend::setConfig(config);
}

pw::Status SPIServiceClass::transfer(pw::span<uint8_t> buffer) {
  return bridge::spi::backend::transfer(buffer);
}

SPIServiceType SPIService;
#endif
