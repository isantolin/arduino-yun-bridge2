#ifndef ETL_FORCE_STD_INITIALIZER_LIST
#define ETL_FORCE_STD_INITIALIZER_LIST
#endif
#include "SPIService.h"

#if BRIDGE_ENABLE_SPI
SPIServiceClass::SPIServiceClass() : _backend(GetSPIBackend()) {}

void SPIServiceClass::begin() { _backend.begin(); }
void SPIServiceClass::end() { _backend.end(); }

pw::Status SPIServiceClass::setConfig(const rpc_pb_SpiConfig& config) {
  return _backend.setConfig(config);
}

pw::Status SPIServiceClass::transfer(pw::span<uint8_t> buffer) {
  return _backend.transfer(buffer);
}

SPIServiceType SPIService;
#endif
