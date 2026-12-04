#ifndef ETL_FORCE_STD_INITIALIZER_LIST
#define ETL_FORCE_STD_INITIALIZER_LIST
#endif
#include "SPIService.h"

#if BRIDGE_ENABLE_SPI
SPIServiceClass::SPIServiceClass() = default;

void SPIServiceClass::begin() {
#if defined(ARDUINO_ARCH_SAMD)
  SPI.begin();
  _initialized = true;
#else
  _initiator.Begin();
#endif
}

void SPIServiceClass::end() {
#if defined(ARDUINO_ARCH_SAMD)
  if (_initialized) SPI.end();
  _initialized = false;
#else
  _initiator.End();
#endif
}

pw::Status SPIServiceClass::setConfig(const rpc_pb_SpiConfig& config) {
#if defined(ARDUINO_ARCH_SAMD)
  switch (config.data_mode) {
    case rpc_pb_SpiDataMode_SPI_DATA_MODE_0: _data_mode = SPI_MODE0; break;
    case rpc_pb_SpiDataMode_SPI_DATA_MODE_1: _data_mode = SPI_MODE1; break;
    case rpc_pb_SpiDataMode_SPI_DATA_MODE_2: _data_mode = SPI_MODE2; break;
    case rpc_pb_SpiDataMode_SPI_DATA_MODE_3: _data_mode = SPI_MODE3; break;
    default: return pw::Status::InvalidArgument();
  }
  switch (config.bit_order) {
    case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_LSB_FIRST: _bit_order = LSBFIRST; break;
    case rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST: _bit_order = MSBFIRST; break;
    default: return pw::Status::InvalidArgument();
  }
  if (config.frequency == 0U) return pw::Status::InvalidArgument();
  _frequency = config.frequency;
  return pw::OkStatus();
#else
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

  if (config.frequency == 0U) {
    return pw::Status::InvalidArgument();
  }
  _initiator.SetFrequency(config.frequency);
  _initiator.SetTimeoutMs(bridge::config::SPI_TIMEOUT_MS);
  return _initiator.Configure(pw::spi::Config{
      .polarity = polarity,
      .phase = phase,
      .bits_per_word = pw::spi::BitsPerWord(8),
      .bit_order = bit_order,
  });
#endif
}

pw::Status SPIServiceClass::transfer(pw::span<uint8_t> buffer) {
#if defined(ARDUINO_ARCH_SAMD)
  if (!_initialized || _frequency == 0U) {
    return pw::Status::FailedPrecondition();
  }
  if (buffer.empty()) return pw::OkStatus();
  SPI.beginTransaction(SPISettings(_frequency, _bit_order, _data_mode));
  for (size_t i = 0; i < buffer.size(); ++i) {
    buffer[i] = SPI.transfer(buffer[i]);
  }
  SPI.endTransaction();
  return pw::OkStatus();
#else
  if (!_initiator.IsInitialized()) {
    return pw::Status::FailedPrecondition();
  }
  if (buffer.empty()) {
    return pw::OkStatus();
  }

  const pw::ConstByteSpan tx =
      pw::as_bytes(pw::span<const uint8_t>(buffer.data(), buffer.size()));
  const pw::ByteSpan rx =
      pw::as_writable_bytes(pw::span<uint8_t>(buffer.data(), buffer.size()));
  return _initiator.WriteRead(tx, rx);
#endif
}
SPIServiceType SPIService;
#endif
