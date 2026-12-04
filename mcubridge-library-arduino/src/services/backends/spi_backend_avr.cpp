#include "SPIBackend.h"

#include <pw_spi_avr/initiator.h>
#include "config/bridge_config.h"

namespace {
class AvrSPIBackend {
 public:
  void begin() { initiator_.Begin(); }
  void end() override { initiator_.End(); }

  pw::Status setConfig(const rpc_pb_SpiConfig& config) override {
    pw::spi::ClockPolarity polarity;
    pw::spi::ClockPhase phase;
    switch (config.data_mode) {
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_0:
        polarity = pw::spi::ClockPolarity::kActiveHigh;
        phase = pw::spi::ClockPhase::kRisingEdge;
        break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_1:
        polarity = pw::spi::ClockPolarity::kActiveHigh;
        phase = pw::spi::ClockPhase::kFallingEdge;
        break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_2:
        polarity = pw::spi::ClockPolarity::kActiveLow;
        phase = pw::spi::ClockPhase::kRisingEdge;
        break;
      case rpc_pb_SpiDataMode_SPI_DATA_MODE_3:
        polarity = pw::spi::ClockPolarity::kActiveLow;
        phase = pw::spi::ClockPhase::kFallingEdge;
        break;
      default:
        return pw::Status::InvalidArgument();
    }

    pw::spi::BitOrder bit_order;
    switch (config.bit_order) {
      case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_LSB_FIRST:
        bit_order = pw::spi::BitOrder::kLsbFirst;
        break;
      case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST:
        bit_order = pw::spi::BitOrder::kMsbFirst;
        break;
      default:
        return pw::Status::InvalidArgument();
    }

    if (config.frequency == 0U) return pw::Status::InvalidArgument();
    initiator_.SetFrequency(config.frequency);
    initiator_.SetTimeoutMs(bridge::config::SPI_TIMEOUT_MS);
    return initiator_.Configure(pw::spi::Config{
        .polarity = polarity,
        .phase = phase,
        .bits_per_word = pw::spi::BitsPerWord(8),
        .bit_order = bit_order,
    });
  }

  pw::Status transfer(pw::span<uint8_t> buffer) override {
    if (!initiator_.IsInitialized()) {
      return pw::Status::FailedPrecondition();
    }
    if (buffer.empty()) return pw::OkStatus();
    const pw::ConstByteSpan tx =
        pw::as_bytes(pw::span<const uint8_t>(buffer.data(), buffer.size()));
    const pw::ByteSpan rx =
        pw::as_writable_bytes(pw::span<uint8_t>(buffer.data(), buffer.size()));
    return initiator_.WriteRead(tx, rx);
  }

 private:
  pw::spi::ArduinoInitiator initiator_;
};

AvrSPIBackend backend;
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
