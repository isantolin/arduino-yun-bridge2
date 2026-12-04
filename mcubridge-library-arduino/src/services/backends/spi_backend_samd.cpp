#include "SPIBackend.h"

#include <SPI.h>
#undef min
#undef max

namespace {
class SamdSPIBackend {
 public:
  void begin() {
    SPI.begin();
    initialized_ = true;
  }

  void end() override {
    if (initialized_) SPI.end();
    initialized_ = false;
  }

  pw::Status setConfig(const rpc_pb_SpiConfig& config) override {
    switch (config.data_mode) {
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_0: data_mode_ = SPI_MODE0; break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_1: data_mode_ = SPI_MODE1; break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_2: data_mode_ = SPI_MODE2; break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_3: data_mode_ = SPI_MODE3; break;
      default: return pw::Status::InvalidArgument();
    }
    switch (config.bit_order) {
      case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_LSB_FIRST: bit_order_ = LSBFIRST; break;
      case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST: bit_order_ = MSBFIRST; break;
      default: return pw::Status::InvalidArgument();
    }
    if (config.frequency == 0U) return pw::Status::InvalidArgument();
    frequency_ = config.frequency;
    return pw::OkStatus();
  }

  pw::Status transfer(pw::span<uint8_t> buffer) override {
    if (!initialized_ || frequency_ == 0U) {
      return pw::Status::FailedPrecondition();
    }
    if (buffer.empty()) return pw::OkStatus();
    SPI.beginTransaction(SPISettings(frequency_, bit_order_, data_mode_));
    for (size_t i = 0; i < buffer.size(); ++i) {
      buffer[i] = SPI.transfer(buffer[i]);
    }
    SPI.endTransaction();
    return pw::OkStatus();
  }

 private:
  uint32_t frequency_ = 0U;
  uint8_t data_mode_ = SPI_MODE0;
  uint8_t bit_order_ = MSBFIRST;
  bool initialized_ = false;
};

SamdSPIBackend backend;
}  // namespace

namespace bridge::spi::backend {
void begin() { backend.begin(); }
void end() { backend.end(); }
pw::Status setConfig(const rpc_pb_SpiConfig& config) {
  return backend.setConfig(config);
}
pw::Status transfer(pw::span<uint8_t> buffer) {
  return backend.transfer(buffer);
}
}  // namespace bridge::spi::backend
