#define PW_LOG_MODULE_NAME "BRG"

#include "Bridge.h"

#include <pw_assert/assert.h>
#include <pw_bytes/endian.h>
#if !defined(BRIDGE_PLATFORM_SAMD)
#include <pw_analog_avr/analog_input.h>
#include <pw_chrono_cooperative/system_timer.h>
#include <pw_digital_io_avr/digital_io.h>
#endif
#include <pw_hdlc/encoder.h>
#include <string.h>

#include <algorithm>
#include <array>
#include <chrono>
#include <utility>

#include "hal/hal.h"
#include "security/security.h"
#include "services/Console.h"
#include "services/DataStore.h"
#include "services/FileSystem.h"
#include "services/Mailbox.h"
#include "services/Process.h"
#include "services/SPIService.h"

namespace {

pw::chrono::SystemClock::duration MillisecondsToSystemClockDuration(
    uint32_t milliseconds) {
  using Duration = pw::chrono::SystemClock::duration;
  return std::chrono::ceil<Duration>(std::chrono::milliseconds(milliseconds));
}

void BridgePanicHook(int) {
  // Assertions are fatal. Put all application outputs into their configured
  // safe state before the backend halts; never write raw bytes to the HDLC
  // UART.
  bridge::hal::forceSafeState();
}

bool isLinkSyncRequest(const pw::rpc::PacketMeta& meta) {
  return meta.destination_is_server() &&
         pw::rpc::internal::UnwrapServiceId(meta.service_id()) ==
             pw::tokenizer::Hash("rpc.pb.SystemService") &&
         pw::rpc::internal::UnwrapMethodId(meta.method_id()) ==
             pw::tokenizer::Hash("LinkSync");
}

bool isLinkResetRequest(const pw::rpc::PacketMeta& meta) {
  return meta.destination_is_server() &&
         pw::rpc::internal::UnwrapServiceId(meta.service_id()) ==
             pw::tokenizer::Hash("rpc.pb.SystemService") &&
         pw::rpc::internal::UnwrapMethodId(meta.method_id()) ==
             pw::tokenizer::Hash("LinkReset");
}

bool isMetricServiceRequest(const pw::rpc::PacketMeta& meta) {
  return pw::rpc::internal::UnwrapServiceId(meta.service_id()) ==
         pw::tokenizer::Hash("pw.metric.proto.MetricService");
}

PW_METRIC_GROUP_GLOBAL(g_bridge_metrics, "bridge");
PW_METRIC_STATIC(g_bridge_metrics, g_metric_tx_frames, "tx_frames", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_rx_frames, "rx_frames", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_safe_state_entries,
                 "safe_state_entries", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_wcet_max_us, "wcet_max_us", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_free_memory_bytes,
                 "free_memory_bytes", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_stack_used_bytes,
                 "stack_used_bytes", 0U);

PW_METRIC_STATIC(g_bridge_metrics, g_metric_pw_transfer_server_starts,
                 "pw_transfer_server_starts", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_pw_transfer_server_completions,
                 "pw_transfer_server_completions", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_pw_transfer_server_failures,
                 "pw_transfer_server_failures", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_pw_transfer_server_aborts,
                 "pw_transfer_server_aborts", 0U);
PW_METRIC_STATIC(g_bridge_metrics, g_metric_pw_transfer_server_duration_ms,
                 "pw_transfer_server_duration_ms", 0U);

// The upstream completion callback reports session/status, not elapsed time.
// Thread<1, 1> permits one active transfer, so this bounded snapshot is enough
// to derive the cumulative duration metric without duplicating transfer state.
uint32_t g_active_transfer_session_id = 0U;
pw::chrono::SystemClock::time_point g_active_transfer_started_at{};
uint32_t g_pw_transfer_server_duration_ms = 0U;
bool g_pw_transfer_server_active = false;

void OnPwTransferServerStart(uint32_t session_id, uint32_t resource_id) {
  (void)resource_id;
  g_active_transfer_session_id = session_id;
  g_active_transfer_started_at = pw::chrono::SystemClock::now();
  g_pw_transfer_server_active = true;
  g_metric_pw_transfer_server_starts.Increment();
}

void OnPwTransferServerEnd(uint32_t session_id, pw::Status status) {
  if (!g_pw_transfer_server_active ||
      session_id != g_active_transfer_session_id) {
    g_metric_pw_transfer_server_failures.Increment();
    return;
  }
  const auto elapsed =
      pw::chrono::SystemClock::now() - g_active_transfer_started_at;
  const auto elapsed_ms =
      std::chrono::duration_cast<std::chrono::milliseconds>(elapsed).count();
  if (elapsed_ms > 0) {
    const uint64_t elapsed_ms_u64 = static_cast<uint64_t>(elapsed_ms);
    const uint64_t remaining_ms =
        static_cast<uint64_t>(UINT32_MAX - g_pw_transfer_server_duration_ms);
    g_pw_transfer_server_duration_ms =
        elapsed_ms_u64 >= remaining_ms
            ? UINT32_MAX
            : g_pw_transfer_server_duration_ms +
                  static_cast<uint32_t>(elapsed_ms_u64);
    g_metric_pw_transfer_server_duration_ms.Set(
        g_pw_transfer_server_duration_ms);
  }
  if (status.ok()) {
    g_metric_pw_transfer_server_completions.Increment();
  } else if (status.code() == pw::Status::Aborted().code() ||
             status.code() == pw::Status::Cancelled().code()) {
    g_metric_pw_transfer_server_aborts.Increment();
  } else {
    g_metric_pw_transfer_server_failures.Increment();
  }
  g_pw_transfer_server_active = false;
}

pw::metric::MetricService g_metric_service(pw::metric::global_metrics,
                                           pw::metric::global_groups);

constexpr uint32_t kMetricValueUnavailable = static_cast<uint32_t>(-1);
constexpr uint8_t kSubReportedBit = 0x80U;

enum class PinRuntimeMode : uint8_t {
  kInput,
  kInputPullup,
  kOutputLow,
  kOutputHigh,
  kPwmLow,
  kPwmHigh,
};

class PackedPinRuntimeModes {
 public:
  static constexpr size_t kPinCount = NUM_DIGITAL_PINS;
  static constexpr size_t kBitsPerPin = 3U;
  static constexpr size_t kStorageBytes = (kPinCount * kBitsPerPin + 7U) / 8U;

  void clear() { storage_.fill(0U); }

  PinRuntimeMode get(uint8_t pin) const {
    const size_t bit_index = static_cast<size_t>(pin) * kBitsPerPin;
    const size_t byte_index = bit_index / 8U;
    const uint8_t shift = static_cast<uint8_t>(bit_index % 8U);
    uint16_t pair = storage_[byte_index];
    if (shift > 5U) {
      pair |= static_cast<uint16_t>(storage_[byte_index + 1U]) << 8U;
    }
    return static_cast<PinRuntimeMode>((pair >> shift) & 0x07U);
  }

  void set(uint8_t pin, PinRuntimeMode mode) {
    const size_t bit_index = static_cast<size_t>(pin) * kBitsPerPin;
    const size_t byte_index = bit_index / 8U;
    const uint8_t shift = static_cast<uint8_t>(bit_index % 8U);
    uint16_t pair = storage_[byte_index];
    if (shift > 5U) {
      pair |= static_cast<uint16_t>(storage_[byte_index + 1U]) << 8U;
    }
    const uint16_t mask = static_cast<uint16_t>(0x07U << shift);
    const uint16_t value =
        static_cast<uint16_t>(static_cast<uint8_t>(mode) & 0x07U) << shift;
    pair = static_cast<uint16_t>((pair & static_cast<uint16_t>(~mask)) | value);
    storage_[byte_index] = static_cast<uint8_t>(pair & 0xFFU);
    if (shift > 5U) {
      storage_[byte_index + 1U] = static_cast<uint8_t>(pair >> 8U);
    }
  }

 private:
  std::array<uint8_t, kStorageBytes> storage_{};
};

static_assert(static_cast<uint8_t>(PinRuntimeMode::kPwmHigh) < 8U);
static_assert(sizeof(PackedPinRuntimeModes) ==
              (NUM_DIGITAL_PINS * 3U + 7U) / 8U);

PackedPinRuntimeModes g_pin_runtime_modes{};

bool isValidDigitalPin(uint32_t pin) {
  return bridge::hal::isValidDigitalPin(pin);
}

bool isValidDigitalOutputPin(uint32_t pin) {
  return bridge::hal::isValidDigitalOutputPin(pin);
}

void setPinRuntimeModeForSafety(
    uint8_t pin, bridge::hal::SafetyPinState state) {
  switch (state) {
    case bridge::hal::SafetyPinState::SAFE_PIN_LOW:
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kOutputLow);
      break;
    case bridge::hal::SafetyPinState::SAFE_PIN_HIGH:
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kOutputHigh);
      break;
    case bridge::hal::SafetyPinState::SAFE_PIN_INPUT_PULLUP:
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kInputPullup);
      break;
    case bridge::hal::SafetyPinState::SAFE_PIN_INPUT:
    default:
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kInput);
      break;
  }
}

void applyDefaultSafeStateToPinsAndRuntimeModes() {
  for (uint16_t index = 0; index < bridge::hal::digitalPinCount(); ++index) {
    const uint8_t pin = static_cast<uint8_t>(index);
    bridge::hal::SafetyPinState state;
    if (!bridge::hal::applyDefaultSafetyPinState(pin, state)) continue;
    setPinRuntimeModeForSafety(pin, state);
  }
}

void refreshMemoryMetrics() {
  g_metric_free_memory_bytes.Set(bridge::hal::getFreeMemory());
  const bridge::hal::StackWatermark watermark =
      bridge::hal::getStackWatermark();
  g_metric_stack_used_bytes.Set(watermark.budget_bytes == 0U
                                    ? kMetricValueUnavailable
                                    : watermark.used_bytes);
}

class GpioRpcService final
    : public rpc::pb::pw_rpc::nanopb::GpioService::Service<GpioRpcService> {
 public:
  pw::Status SetPinMode(const rpc_pb_PinMode& request, rpc_pb_Empty&) {
    return BridgeClass::_handleSetPinMode(request);
  }

  pw::Status DigitalWrite(const rpc_pb_DigitalWrite& request, rpc_pb_Empty&) {
    return BridgeClass::_handleDigitalWrite(request);
  }

  pw::Status AnalogWrite(const rpc_pb_AnalogWrite& request, rpc_pb_Empty&) {
    return BridgeClass::_handleAnalogWrite(request);
  }

  pw::Status DigitalRead(const rpc_pb_PinRead& request,
                         rpc_pb_DigitalReadResponse& response) {
    if (!isValidDigitalPin(request.pin)) {
      return pw::Status::InvalidArgument();
    }
    // Observation-only mode leaves pin direction and pull-up unchanged.
    pw::digital_io::ArduinoDigitalInOut input(
        static_cast<uint8_t>(request.pin), false,
        pw::digital_io::State::kInactive, false);
    (void)input.Enable();
    const auto value = input.GetState();
    response.value =
        (value.ok() && value.value() == pw::digital_io::State::kActive) ? 1U
                                                                        : 0U;
    return value.status();
  }

  pw::Status AnalogRead(const rpc_pb_PinRead& request,
                        rpc_pb_AnalogReadResponse& response) {
    if (!isValidDigitalPin(request.pin)) return pw::Status::InvalidArgument();
    pw::analog::ArduinoAnalogInput input(static_cast<uint8_t>(request.pin),
                                         bridge::config::ADC_MAX_SAMPLE);
    const auto sample =
        input.TryReadUntil(pw::chrono::SystemClock::time_point::max());
    if (sample.ok()) response.value = static_cast<uint32_t>(sample.value());
    return sample.status();
  }

  void SubscribePins(
      const rpc_pb_PinSubscribeRequest& request,
      pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>& writer) {
    Bridge._handlePinSubscribe(request, writer);
  }
};

class SystemRpcService final
    : public rpc::pb::pw_rpc::nanopb::SystemService::Service<SystemRpcService> {
 public:
  pw::Status GetVersion(const rpc_pb_SubscribeRequest&,
                        rpc_pb_VersionResponse& response) {
    BridgeClass::_fillVersion(response);
    return pw::OkStatus();
  }

  pw::Status GetFreeMemory(const rpc_pb_SubscribeRequest&,
                           rpc_pb_FreeMemoryResponse& response) {
    BridgeClass::_fillFreeMemory(response);
    return pw::OkStatus();
  }

  pw::Status LinkSync(const rpc_pb_LinkSync& request,
                      rpc_pb_LinkSync& response) {
    Bridge._handleLinkSync(request, response);
    return pw::OkStatus();
  }

  pw::Status LinkReset(const rpc_pb_SubscribeRequest&, rpc_pb_Empty&) {
    Bridge._handleLinkReset();
    return pw::OkStatus();
  }

  pw::Status GetCapabilities(const rpc_pb_SubscribeRequest&,
                             rpc_pb_Capabilities& response) {
    Bridge._fillCapabilities(response);
    return pw::OkStatus();
  }

  pw::Status SetBaudrate(const rpc_pb_SetBaudratePacket& request,
                         rpc_pb_SetBaudratePacket& response) {
    response = rpc_pb_SetBaudratePacket_init_default;
    return Bridge._handleSetBaudrate(request);
  }

  pw::Status EnterBootloader(const rpc_pb_EnterBootloader& request,
                             rpc_pb_Empty&) {
    return Bridge._handleEnterBootloader(request);
  }

  pw::Status Xoff(const rpc_pb_SubscribeRequest&, rpc_pb_Empty&) {
    return pw::OkStatus();
  }

  pw::Status Xon(const rpc_pb_SubscribeRequest&, rpc_pb_Empty&) {
    return pw::OkStatus();
  }
};

class ClockSyncRpcService final
    : public rpc::pb::pw_rpc::nanopb::ClockSyncService::Service<
          ClockSyncRpcService> {
 public:
  pw::Status ClockSync(const rpc_pb_ClockSyncRequest& request,
                       rpc_pb_ClockSyncResponse& response) {
    response.host_time_us = request.host_time_us;
    response.mcu_time_us = bridge::hal::nowMicros();
    return pw::OkStatus();
  }
};

#if BRIDGE_ENABLE_SPI
class SpiRpcService final
    : public rpc::pb::pw_rpc::nanopb::SpiService::Service<SpiRpcService> {
 public:
  pw::Status Begin(const rpc_pb_SubscribeRequest&, rpc_pb_Empty&) {
    SPIService.begin();
    return pw::OkStatus();
  }

  pw::Status End(const rpc_pb_SubscribeRequest&, rpc_pb_Empty&) {
    SPIService.end();
    return pw::OkStatus();
  }

  pw::Status SetConfig(const rpc_pb_SpiConfig& request, rpc_pb_Empty&) {
    return SPIService.setConfig(request);
  }

  pw::Status Transfer(const rpc_pb_SpiTransfer& request,
                      rpc_pb_SpiTransferResponse& response) {
    const size_t len = std::min(static_cast<size_t>(request.data.size),
                                sizeof(response.data.bytes));
    std::copy_n(request.data.bytes, len, response.data.bytes);
    const pw::Status status =
        SPIService.transfer(pw::span<uint8_t>(response.data.bytes, len));
    if (!status.ok()) return status;
    response.data.size = static_cast<pb_size_t>(len);
    return pw::OkStatus();
  }
};
#endif

#if BRIDGE_ENABLE_FILESYSTEM
class FileSystemRpcService final
    : public rpc::pb::pw_rpc::nanopb::FileSystemService::Service<
          FileSystemRpcService> {
 public:
  pw::Status Remove(const rpc_pb_FileRemove& request, rpc_pb_Empty&) {
    FileSystem._onRemove(request);
    return pw::OkStatus();
  }

  // Uploads only flow MCU -> MPU (FileSystem.upload()); the MCU never
  // serves them.
  pw::Status Upload(const rpc_pb_FileUpload&, rpc_pb_Empty&) {
    return pw::Status::Unimplemented();
  }

  pw::Status Download(const rpc_pb_FileDownload&, rpc_pb_Empty&) {
    return pw::Status::Unimplemented();
  }
};
#endif

#if BRIDGE_ENABLE_MAILBOX
class MailboxRpcService final
    : public rpc::pb::pw_rpc::nanopb::MailboxService::Service<
          MailboxRpcService> {
 public:
  pw::Status Push(const rpc_pb_MailboxPush& request, rpc_pb_Empty&) {
    return Mailbox._enqueue(
               pw::span<const uint8_t>(request.data.bytes, request.data.size))
               ? pw::OkStatus()
               : pw::Status::ResourceExhausted();
  }

  pw::Status Read(const rpc_pb_SubscribeRequest&, rpc_pb_MailboxReadResponse&) {
    return pw::Status::NotFound();
  }

  pw::Status Available(const rpc_pb_SubscribeRequest&,
                       rpc_pb_MailboxAvailableResponse&) {
    return pw::Status::NotFound();
  }

  pw::Status Processed(const rpc_pb_MailboxProcessed&, rpc_pb_Empty&) {
    return pw::Status::NotFound();
  }
};
#endif

GpioRpcService g_gpio_service;
SystemRpcService g_system_service;
ClockSyncRpcService g_clock_sync_service;
#if BRIDGE_ENABLE_SPI
SpiRpcService g_spi_service;
#endif
#if BRIDGE_ENABLE_FILESYSTEM
FileSystemRpcService g_file_system_service;
#endif
#if BRIDGE_ENABLE_MAILBOX
MailboxRpcService g_mailbox_service;
#endif
BridgeClass* g_rpc_services_owner = nullptr;
BridgeClass* g_observers_owner = nullptr;

}  // namespace

void BridgeClass::_clearObservers() {
  _observers.clear();
  if (g_observers_owner == this) {
    g_observers_owner = nullptr;
  }
}

void BridgeClass::_notifyObservers(bridge::SystemEvent event) {
  for (bridge::BridgeObserver& observer : _observers) {
    observer.notification(event);
  }
}

void BridgeClass::_initObservers() {
  if (g_observers_owner != nullptr) {
    g_observers_owner->_clearObservers();
  }
  _observers.clear();
#if BRIDGE_ENABLE_SPI
  _observers.push_front(SPIService);
#endif
#if BRIDGE_ENABLE_PROCESS
  _observers.push_front(Process);
#endif
#if BRIDGE_ENABLE_MAILBOX
  _observers.push_front(Mailbox);
#endif
#if BRIDGE_ENABLE_DATASTORE
  _observers.push_front(DataStore);
#endif
#if BRIDGE_ENABLE_CONSOLE
  _observers.push_front(Console);
#endif
  g_observers_owner = this;
}

BridgeClass::BridgeClass(Stream& stream)
    : _stream(&stream),
      _arduino_stream(stream),
      _hdlc_decoder(
          pw::ByteSpan(_hdlc_rx_storage.data(), _hdlc_rx_storage.size())),
      _aead_rpc_channel_output(*this),
      _rpc_channel(pw::rpc::Channel::Create<1>(&_aead_rpc_channel_output)),
      _rpc_client(pw::span<pw::rpc::Channel>(&_rpc_channel, 1)),
      _rpc_server(pw::span<pw::rpc::Channel>(&_rpc_channel, 1)),
      _transfer_thread(pw::ByteSpan(_transfer_chunk_storage.data(),
                                    _transfer_chunk_storage.size()),
                       pw::ByteSpan(_transfer_encode_storage.data(),
                                    _transfer_encode_storage.size())),
      _transfer_service(
          _transfer_thread, kTransferChunkBufferSize,
          [](uint32_t session_id, uint32_t resource_id) {
            OnPwTransferServerStart(session_id, resource_id);
          },
          [](uint32_t session_id, pw::Status status) {
            OnPwTransferServerEnd(session_id, status);
          }),
      _transfer_client(_rpc_client, 1, _transfer_thread,
                       kTransferChunkBufferSize),
      _baudrate_timer([this](pw::chrono::SystemClock::time_point) {
        this->_onBaudrateChange();
      }),
      _bootloader_timer([](pw::chrono::SystemClock::time_point) {
        bridge::hal::enterBootloader();
      }),
      _handshake_timer([this](pw::chrono::SystemClock::time_point) {
        this->_onHandshakeTimeout();
      }) {
  bridge::hal::installPanicHook(BridgePanicHook);
}

BridgeClass::BridgeClass(HardwareSerial& serial)
    : BridgeClass(static_cast<Stream&>(serial)) {
  _hardware_serial = &serial;
}

void BridgeClass::_unregisterRpcServices() {
  if (!_rpc_services_registered) return;
  PW_ASSERT(g_rpc_services_owner == this);
  _rpc_server.UnregisterService(g_gpio_service, g_system_service,
                                g_clock_sync_service
#if BRIDGE_ENABLE_SPI
                                ,
                                g_spi_service
#endif
#if BRIDGE_ENABLE_FILESYSTEM
                                ,
                                g_file_system_service
#endif
#if BRIDGE_ENABLE_MAILBOX
                                ,
                                g_mailbox_service
#endif
                                ,
                                _transfer_service, g_metric_service);
  _rpc_services_registered = false;
  g_rpc_services_owner = nullptr;
}

BridgeClass::~BridgeClass() {
  // Detach external stream references first so teardown never performs I/O on
  // a stream whose lifetime has already ended.
  bridge::hal::setLogSink(nullptr);
  _stream = nullptr;
  _hardware_serial = nullptr;
  _arduino_stream.setStream(static_cast<Stream*>(nullptr));
#if BRIDGE_ENABLE_FILESYSTEM
  FileSystemClass::unregisterUploadHandler(_transfer_service);
  FileSystemClass::unregisterDownloadHandler(_transfer_service);
#endif
  _pin_stream_writer.reset();
  _clearObservers();
  _unregisterRpcServices();
  rpc::security::secure_zero(
      pw::span<uint8_t>(_shared_secret.data(), _shared_secret.size()));
  _shared_secret.clear();
  rpc::security::secure_zero(
      pw::span<uint8_t>(_session_aead_keys.data(), _session_aead_keys.size()));
}

pw::Status BridgeClass::AeadRpcChannelOutput::Send(pw::ConstByteSpan packet) {
  if (bridge_._stream == nullptr) return pw::Status::Unavailable();
  if (!bridge_._hasFlag(FLAG_TX_ENABLED)) {
    return pw::Status::FailedPrecondition();
  }

  if (bridge_._rpc_plaintext_response || bridge_._shared_secret.empty()) {
    const pw::Status status = pw::hdlc::RpcChannelOutput::Send(packet);
    if (status.ok()) g_metric_tx_frames.Increment();
    return status;
  }

  constexpr size_t kAeadOverhead =
      rpc::RPC_AEAD_COUNTER_SIZE + rpc::RPC_AEAD_TAG_SIZE;
  if (!bridge_._session_keys_ready) return pw::Status::Unavailable();
  if (packet.size() > bridge::config::RX_BUFFER_SIZE - kAeadOverhead ||
      bridge_._tx_aead_counter == UINT64_MAX) {
    return pw::Status::ResourceExhausted();
  }

  // Stream AEAD chunks directly into Pigweed's upstream HDLC encoder. The
  // wire envelope remains counter || ciphertext || tag, but no full-frame
  // ciphertext copy is retained in BridgeClass SRAM.
  const auto plaintext = pw::span<const uint8_t>(
      reinterpret_cast<const uint8_t*>(packet.data()), packet.size());
  if (!bridge_._writeEncryptedHdlcFrame(rpc::RPC_HDLC_ADDRESS_RPC, plaintext)) {
    return pw::Status::Unavailable();
  }
  g_metric_tx_frames.Increment();
  return pw::OkStatus();
}

void BridgeClass::setStream(Stream& stream) {
  // Generic streams (USB CDC, sockets, emulator shims) have no baud rate.
  _stream = &stream;
  _arduino_stream.setStream(stream);
  _hardware_serial = nullptr;
}

void BridgeClass::setStream(HardwareSerial& serial) {
  setStream(static_cast<Stream&>(serial));
  _hardware_serial = &serial;
}

void BridgeClass::_initializeRuntime() {
  // Reinitialization must invalidate callbacks from the previous runtime,
  // including when begin() exits early during validation or registration.
  _baudrate_timer.Cancel();
  _bootloader_timer.Cancel();
  _handshake_timer.Cancel();
  _pending_baudrate = 0U;

  g_pin_runtime_modes.clear();
  _initObservers();
  _state_flags = 0U;
  _clearLinkSession();

  bridge::hal::setLogSink(
      [](uint8_t /*level*/, const uint8_t* log_data, size_t size) {
        (void)Bridge.sendLogStream(pw::span<const uint8_t>(log_data, size));
      });

  if (_rpc_services_registered) return;
  if (g_rpc_services_owner != nullptr) {
    g_rpc_services_owner->_unregisterRpcServices();
  }
  _rpc_server.RegisterService(g_gpio_service, g_system_service,
                              g_clock_sync_service
#if BRIDGE_ENABLE_SPI
                              ,
                              g_spi_service
#endif
#if BRIDGE_ENABLE_FILESYSTEM
                              ,
                              g_file_system_service
#endif
#if BRIDGE_ENABLE_MAILBOX
                              ,
                              g_mailbox_service
#endif
                              ,
                              _transfer_service, g_metric_service);
  _rpc_services_registered = true;
  g_rpc_services_owner = this;
}

void BridgeClass::begin(uint32_t baudrate, const char* secret) {
  _initializeRuntime();
  g_metric_tx_frames.Set(0U);
  g_metric_rx_frames.Set(0U);
  g_metric_safe_state_entries.Set(0U);
  g_metric_wcet_max_us.Set(0U);
  g_metric_pw_transfer_server_starts.Set(0U);
  g_metric_pw_transfer_server_completions.Set(0U);
  g_metric_pw_transfer_server_failures.Set(0U);
  g_metric_pw_transfer_server_aborts.Set(0U);
  g_metric_pw_transfer_server_duration_ms.Set(0U);
  g_active_transfer_session_id = 0U;
  g_pw_transfer_server_duration_ms = 0U;
  g_pw_transfer_server_active = false;
  refreshMemoryMetrics();

  rpc::security::secure_zero(
      pw::span<uint8_t>(_shared_secret.data(), _shared_secret.size()));
  _shared_secret.clear();
  bool secret_too_long = false;
  if (secret != nullptr) {
    const size_t secret_length = strlen(secret);
    if (secret_length > _shared_secret.capacity()) {
      secret_too_long = true;
    } else {
      const uint8_t* const data_ptr = reinterpret_cast<const uint8_t*>(secret);
      _shared_secret.assign(data_ptr, data_ptr + secret_length);
    }
  }
  bridge::hal::init();
  applyDefaultSafeStateToPinsAndRuntimeModes();
  if (!_fsm.is_started()) _fsm.start();
  _fsm.receive(bridge::fsm::Event::kReset);

  if (secret_too_long) {
    _setFlag(FLAG_INIT_FATAL, true);
    emitStatus(pw::Status::InvalidArgument());
    enterSafeState();
    _fsm.receive(bridge::fsm::Event::kTimeout);
    return;
  }

#if BRIDGE_ENABLE_FILESYSTEM
  if (!FileSystemClass::registerUploadHandler(_transfer_service,
                                              _transfer_thread) ||
      !FileSystemClass::registerDownloadHandler(_transfer_service,
                                                _transfer_thread)) {
    _setFlag(FLAG_INIT_FATAL, true);
    emitStatus(pw::Status::Unavailable());
    enterSafeState();
    _fsm.receive(bridge::fsm::Event::kTimeout);
    return;
  }
#endif

  _setFlag(FLAG_POST_PASSED, bridge::hal::run_power_on_self_tests());
  if (!_hasFlag(FLAG_POST_PASSED)) {
    _setFlag(FLAG_INIT_FATAL, true);
    enterSafeState();
    _fsm.receive(bridge::fsm::Event::kTimeout);
    return;
  }

  if (baudrate > 0 && _hardware_serial) _hardware_serial->begin(baudrate);
  _setFlag(FLAG_TX_ENABLED, true);
  _baudrate_timer.Cancel();
  _bootloader_timer.Cancel();
  // The legacy timer manager started the initial handshake timeout as soon
  // as begin() completed. Preserve that startup behavior with the cooperative
  // Pigweed timer; a successful LinkSync cancels it.
  _handshake_timer.InvokeAfter(
      MillisecondsToSystemClockDuration(_response_timeout_ms));
}

void BridgeClass::process() {
  const uint32_t start_us = bridge::hal::nowMicros();
  _watchdogTask();
  _serialTask();
  const pw::Status transfer_status = _transfer_thread.Poll(2);
  if (!transfer_status.ok() && transfer_status != pw::Status::Unavailable()) {
    emitStatus(transfer_status);
  }
  _timerTask();
  _subscriptionTask();
#if BRIDGE_ENABLE_CONSOLE
  Console.process();
#endif
#if BRIDGE_ENABLE_MAILBOX
  Mailbox.process();
#endif
  const uint32_t elapsed_us = bridge::hal::nowMicros() - start_us;
  _wcet_max_micros = std::max(_wcet_max_micros, elapsed_us);
  g_metric_wcet_max_us.Set(_wcet_max_micros);
}

void BridgeClass::resetWcetStats() {
  _wcet_max_micros = 0;
  g_metric_wcet_max_us.Set(0U);
}

void BridgeClass::_watchdogTask() {
  bridge::hal::watchdog_kick();
  if (_watchdog_timeout_ms > 0 && isSynchronized()) {
    if (bridge::hal::nowMillis() - _last_rx_ms > _watchdog_timeout_ms) {
      enterSafeState();
    }
  }
}

pw::ByteSpan BridgeClass::_mutableHdlcFrameData(const pw::hdlc::Frame& frame) {
  // This helper is only used with Frames returned by _hdlc_decoder.Process(),
  // so frame.data() points into this instance's mutable receive storage.
  const pw::ConstByteSpan frame_data = frame.data();
  const uintptr_t storage_begin =
      reinterpret_cast<uintptr_t>(_hdlc_rx_storage.data());
  const uintptr_t frame_begin = reinterpret_cast<uintptr_t>(frame_data.data());
  PW_ASSERT(frame_begin >= storage_begin);
  const uintptr_t frame_offset = frame_begin - storage_begin;
  PW_ASSERT(frame_offset <= _hdlc_rx_storage.size());
  const size_t offset = static_cast<size_t>(frame_offset);
  PW_ASSERT(frame_data.size() <= _hdlc_rx_storage.size() - offset);
  return {_hdlc_rx_storage.data() + offset, frame_data.size()};
}

void BridgeClass::_serialTask() {
  if (!_stream) return;
  // Drain up to RX_BUFFER_SIZE bytes per pass, but through a small stack
  // chunk: a complete frame is dispatched (RPC handler + AEAD response) while
  // this buffer is live, and on the ATmega2560 a full RX_BUFFER_SIZE copy here
  // pushed that call chain past the stack into .bss.
  constexpr size_t kReadChunkSize = 32U;
  static_assert(bridge::config::RX_BUFFER_SIZE % kReadChunkSize == 0U);
  constexpr size_t kReadPasses =
      bridge::config::RX_BUFFER_SIZE / kReadChunkSize;
  std::array<pw::ByteSpan::element_type, kReadChunkSize> chunk{};
  for (size_t pass = 0; pass < kReadPasses; ++pass) {
    const auto read_result =
        _arduino_stream.Read(pw::ByteSpan(chunk.data(), chunk.size()));
    if (!read_result.ok()) break;  // no data: DoRead never returns 0 bytes OK
    const pw::ConstByteSpan rx_span = read_result.value();
    for (const pw::ByteSpan::element_type byte : rx_span) {
      auto result = _hdlc_decoder.Process(byte);
      if (result.ok()) {
        _handleReceivedHdlcFrame(result.value());
      }
    }
  }

  const int avail = _stream->available();
  // Arduino Stream::available() is signed. Keep its native type and convert
  // the fixed uint16 thresholds explicitly; negative sentinel values must not
  // become large unsigned queue depths.
  const int xoff_threshold =
      static_cast<int>(bridge::config::FLOW_CONTROL_XOFF_THRESHOLD);
  const int xon_threshold =
      static_cast<int>(bridge::config::FLOW_CONTROL_XON_THRESHOLD);
  if (!_hasFlag(FLAG_SERIAL_XOFF) && avail > xoff_threshold) {
    _setFlag(FLAG_SERIAL_XOFF, true);
    _sendFlowControl(true);
  } else if (_hasFlag(FLAG_SERIAL_XOFF) && avail < xon_threshold) {
    _setFlag(FLAG_SERIAL_XOFF, false);
    _sendFlowControl(false);
  }
}

namespace {
// Received plaintext lives in the HDLC decoder buffer (decrypted in place).
void zeroReceivedPlaintext(pw::span<uint8_t> plaintext) {
  rpc::security::secure_zero(plaintext);
}
}  // namespace

void BridgeClass::_handleReceivedHdlcFrame(const pw::hdlc::Frame& frame) {
  if (_hasFlag(FLAG_INIT_FATAL)) {
    emitStatus(pw::Status::FailedPrecondition());
    return;
  }
  const pw::ConstByteSpan frame_data = frame.data();
  const pw::ByteSpan mutable_frame_data = _mutableHdlcFrameData(frame);

  _last_rx_ms = bridge::hal::nowMillis();
  g_metric_rx_frames.Increment();
  const uint64_t addr = frame.address();
  const auto raw_data = pw::span<const uint8_t>(
      reinterpret_cast<const uint8_t*>(frame_data.data()), frame_data.size());
  const auto mutable_raw_data =
      pw::span<uint8_t>(reinterpret_cast<uint8_t*>(mutable_frame_data.data()),
                        mutable_frame_data.size());
  pw::span<const uint8_t> data = raw_data;
  pw::span<uint8_t> plaintext;
  pw::Result<pw::rpc::PacketMeta> meta_result = pw::Status::DataLoss();
  bool decrypted = false;

  if (addr == rpc::RPC_HDLC_ADDRESS_RPC) {
    const auto raw_meta = pw::rpc::PacketMeta::FromBuffer(frame.data());
    const bool clear_link_reset =
        raw_meta.ok() && isLinkResetRequest(raw_meta.value());

    if (!_shared_secret.empty() && _session_keys_ready && !clear_link_reset) {
      if (!_decryptHdlcFrame(addr, mutable_raw_data, plaintext)) {
        emitStatus(pw::Status::Unauthenticated());
        return;
      }
      data = pw::span<const uint8_t>(plaintext.data(), plaintext.size());
      decrypted = true;
    } else if (!_shared_secret.empty() && !_session_keys_ready) {
      if (!raw_meta.ok() ||
          (!isLinkSyncRequest(raw_meta.value()) && !clear_link_reset)) {
        emitStatus(pw::Status::Unauthenticated());
        enterSafeState();
        return;
      }
    }

    if (!decrypted) {
      meta_result = raw_meta;
    }
  } else if (!_shared_secret.empty()) {
    if (!_session_keys_ready ||
        !_decryptHdlcFrame(addr, mutable_raw_data, plaintext)) {
      emitStatus(pw::Status::Unauthenticated());
      return;
    }
    data = pw::span<const uint8_t>(plaintext.data(), plaintext.size());
    decrypted = true;
  }

  if (addr == rpc::RPC_HDLC_ADDRESS_RPC) {
    if (decrypted) {
      meta_result = pw::rpc::PacketMeta::FromBuffer(pw::as_bytes(data));
    }
    if (!meta_result.ok()) {
      if (decrypted) {
        zeroReceivedPlaintext(plaintext);
      }
      emitStatus(pw::Status::InvalidArgument());
      return;
    }
    const auto& meta = meta_result.value();
    if (meta.destination_is_server()) {
      if (!_shared_secret.empty() && _session_keys_ready &&
          isLinkSyncRequest(meta)) {
        emitStatus(pw::Status::FailedPrecondition());
        PW_DASSERT(decrypted);
        zeroReceivedPlaintext(plaintext);
        return;
      }
      if (!_shared_secret.empty() && !isSynchronized() &&
          !isLinkSyncRequest(meta) && !isLinkResetRequest(meta)) {
        emitStatus(pw::Status::FailedPrecondition());
        enterSafeState();
        PW_DASSERT(decrypted);
        zeroReceivedPlaintext(plaintext);
        return;
      }
      if (isMetricServiceRequest(meta)) {
        refreshMemoryMetrics();
      }
      const bool was_link_sync = isLinkSyncRequest(meta);
      _rpc_plaintext_response = was_link_sync;
      const auto status = _rpc_server.ProcessPacket(pw::as_bytes(data));
      _rpc_plaintext_response = false;
      if (was_link_sync && isSynchronized()) {
        PW_LOG_INFO("BRIDGE_HANDSHAKE_OK");
      }
      if (!status.ok()) emitStatus(status);
      _emitStackWatermarkLog();
    } else {
      (void)_rpc_client.ProcessPacket(pw::as_bytes(data));
      _emitStackWatermarkLog();
    }
  }
#if BRIDGE_ENABLE_CONSOLE
  else if (addr == rpc::RPC_HDLC_ADDRESS_CONSOLE) {
    Console.pushBytes(data.data(), data.size());
  }
#endif
  if (decrypted) {
    zeroReceivedPlaintext(plaintext);
  }
}

bool BridgeClass::_writeHdlcFrame(uint64_t address,
                                  pw::span<const uint8_t> data,
                                  bool plaintext) {
  if (!_stream) return false;
  const bool ok =
      (plaintext || _shared_secret.empty())
          ? pw::hdlc::WriteUIFrame(address, pw::as_bytes(data), _arduino_stream)
                .ok()
          : _writeEncryptedHdlcFrame(address, data);
  if (ok) g_metric_tx_frames.Increment();
  return ok;
}

bool BridgeClass::_writeEncryptedHdlcFrame(uint64_t address,
                                           pw::span<const uint8_t> data) {
  constexpr size_t kAeadOverhead =
      rpc::RPC_AEAD_COUNTER_SIZE + rpc::RPC_AEAD_TAG_SIZE;
  if (!_session_keys_ready || address > UINT8_MAX ||
      data.size() > bridge::config::RX_BUFFER_SIZE - kAeadOverhead ||
      _tx_aead_counter == UINT64_MAX) {
    return false;
  }

  static_assert(rpc::RPC_AEAD_NONCE_SIZE == 4U + rpc::RPC_AEAD_COUNTER_SIZE);
  static_assert(rpc::RPC_AEAD_COUNTER_SIZE == sizeof(uint64_t));
  std::array<uint8_t, rpc::RPC_AEAD_NONCE_SIZE> nonce{};
  std::array<uint8_t, 1U + rpc::RPC_AEAD_COUNTER_SIZE> aad{};
  const uint64_t counter = ++_tx_aead_counter;
  aad[0] = static_cast<uint8_t>(address);
  pw::bytes::CopyInOrder(pw::endian::big, counter, nonce.data() + 4U);
  std::copy_n(nonce.data() + 4U, rpc::RPC_AEAD_COUNTER_SIZE, aad.data() + 1U);

  // AEAD emits bounded chunks into Pigweed's upstream HDLC encoder. This
  // preserves the authenticated wire envelope without a frame-sized stack copy.
  pw::hdlc::Encoder encoder(_arduino_stream);
  const auto write_chunk = [&encoder](pw::span<const uint8_t> chunk) {
    return encoder.WriteData(pw::as_bytes(chunk)).ok();
  };
  const bool frame_started = encoder.StartUnnumberedFrame(address).ok();
  bool ok = frame_started && write_chunk(pw::span<const uint8_t>(
                                 aad.data() + 1U, rpc::RPC_AEAD_COUNTER_SIZE));
  ok = ok && rpc::security::aead_encrypt_chunked(
                 pw::span<const uint8_t>(
                     _session_aead_keys.data() + rpc::RPC_AEAD_KEY_SIZE,
                     rpc::RPC_AEAD_KEY_SIZE),
                 pw::span<const uint8_t>(nonce), pw::span<const uint8_t>(aad),
                 data, rpc::security::AeadOutputSink(write_chunk));
  if (ok) {
    ok = encoder.FinishFrame().ok();
  }
  if (frame_started && !ok) {
    // Emit a raw terminating HDLC flag without a valid FCS so the next
    // frame's leading flag is not absorbed into this failed transmission.
    constexpr std::byte kAbortFlag = std::byte{0x7E};
    (void)_arduino_stream.Write(pw::ConstByteSpan(&kAbortFlag, 1U));
  }
  rpc::security::secure_zero(pw::span<uint8_t>(nonce));
  rpc::security::secure_zero(pw::span<uint8_t>(aad));
  return ok;
}

bool BridgeClass::_decryptHdlcFrame(uint64_t address,
                                    pw::span<uint8_t> envelope,
                                    pw::span<uint8_t>& plaintext) {
  plaintext = {};
  const size_t overhead = rpc::RPC_AEAD_COUNTER_SIZE + rpc::RPC_AEAD_TAG_SIZE;
  if (!_session_keys_ready || address > UINT8_MAX ||
      envelope.size() < overhead) {
    return false;
  }

  static_assert(rpc::RPC_AEAD_NONCE_SIZE == 4U + rpc::RPC_AEAD_COUNTER_SIZE);
  static_assert(rpc::RPC_AEAD_COUNTER_SIZE == sizeof(uint64_t));
  const uint64_t counter =
      pw::bytes::ReadInOrder<uint64_t>(pw::endian::big, envelope.data());
  if (counter == 0 || counter <= _rx_aead_counter) {
    return false;
  }

  std::array<uint8_t, rpc::RPC_AEAD_NONCE_SIZE> nonce{};
  std::array<uint8_t, 1U + rpc::RPC_AEAD_COUNTER_SIZE> aad{};
  aad[0] = static_cast<uint8_t>(address);
  std::copy_n(envelope.data(), rpc::RPC_AEAD_COUNTER_SIZE, nonce.begin() + 4U);
  std::copy_n(envelope.data(), rpc::RPC_AEAD_COUNTER_SIZE, aad.begin() + 1U);

  const size_t ciphertext_size = envelope.size() - overhead;
  uint8_t* const ciphertext = envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE;
  const uint8_t* const tag = ciphertext + ciphertext_size;
  // The mutable span originates from BridgeClass's HDLC receive storage.
  // wolfCrypt authenticates the ciphertext before overwriting it with
  // plaintext, avoiding a second RX_BUFFER_SIZE allocation on the AVR.
  const bool decrypted = rpc::security::aead_decrypt(
      pw::span<const uint8_t>(_session_aead_keys.data(),
                              rpc::RPC_AEAD_KEY_SIZE),
      pw::span<const uint8_t>(nonce.data(), nonce.size()),
      pw::span<const uint8_t>(aad.data(), aad.size()),
      pw::span<const uint8_t>(ciphertext, ciphertext_size),
      pw::span<const uint8_t>(tag, rpc::RPC_AEAD_TAG_SIZE),
      pw::span<uint8_t>(ciphertext, ciphertext_size));
  rpc::security::secure_zero(pw::span<uint8_t>(nonce.data(), nonce.size()));
  rpc::security::secure_zero(pw::span<uint8_t>(aad.data(), aad.size()));
  if (!decrypted) {
    return false;
  }

  _rx_aead_counter = counter;
  plaintext = pw::span<uint8_t>(ciphertext, ciphertext_size);
  return true;
}

void BridgeClass::_clearLinkSession() {
  _baudrate_timer.Cancel();
  _bootloader_timer.Cancel();
  _pending_baudrate = 0U;
  _pin_subscriptions.clear();
#if BRIDGE_ENABLE_FILESYSTEM
  FileSystemClass::_resetUpload();
  FileSystemClass::_resetDownload();
#endif
  _pin_stream_writer = {};
  rpc::security::secure_zero(
      pw::span<uint8_t>(_session_aead_keys.data(), _session_aead_keys.size()));
  _tx_aead_counter = 0;
  _rx_aead_counter = 0;
  _session_keys_ready = false;
  _last_reported_stack_used = 0;
}

void BridgeClass::_emitStackWatermarkLog() {
  if (!isSynchronized() || !isRpcTxReady()) return;
  const auto wm = bridge::hal::getStackWatermark();
  if (wm.budget_bytes == 0U || wm.used_bytes == _last_reported_stack_used) {
    return;
  }
  _last_reported_stack_used = wm.used_bytes;
  g_metric_stack_used_bytes.Set(wm.used_bytes);
  PW_LOG_INFO("MCU_STACK_WATERMARK used=%u budget=%u",
              static_cast<unsigned>(wm.used_bytes),
              static_cast<unsigned>(wm.budget_bytes));
}

void BridgeClass::_timerTask() {
  (void)pw::chrono::cooperative::PollSystemTimers();
}

bool BridgeClass::isSynchronized() const { return _fsm.isSynchronized(); }

bool BridgeClass::awaitSynchronization(uint32_t timeout_ms,
                                       uint32_t poll_delay_ms) {
  const uint32_t start_ms = bridge::hal::nowMillis();
  const uint32_t step_ms = poll_delay_ms > 1U ? poll_delay_ms : 1U;
  do {
    process();
    if (isSynchronized() || bridge::hal::nowMillis() - start_ms >= timeout_ms) {
      break;
    }
    bridge::hal::delayMilliseconds(step_ms);
  } while (true);
  if (isSynchronized()) return true;
  enterSafeState();
  return false;
}

void BridgeClass::enterSafeState() {
  g_metric_safe_state_entries.Increment();
  if (isSynchronized()) {
    PW_LOG_WARN("BRIDGE_SAFE_STATE");
  }
  _clearLinkSession();
  applyDefaultSafeStateToPinsAndRuntimeModes();
  for (const SafetyPinEntry& entry : _safety_pins) {
    if (bridge::hal::applySafetyPin(entry.pin, entry.state)) {
      setPinRuntimeModeForSafety(entry.pin, entry.state);
    }
  }
  _setFlag(FLAG_TX_ENABLED, false);
  _setFlag(FLAG_SERIAL_XOFF, false);
  _fsm.receive(bridge::fsm::Event::kReset);
  _notifyObservers(bridge::SystemEvent::SAFE_STATE_ENTERED);
}

void BridgeClass::registerSafetyPin(uint8_t pin, SafetyPinState state) {
  const auto it = std::find_if(
      _safety_pins.begin(), _safety_pins.end(),
      [pin](const SafetyPinEntry& entry) { return entry.pin == pin; });
  if (it != _safety_pins.end()) {
    it->state = state;
  } else if (!_safety_pins.full()) {
    _safety_pins.push_back({pin, state});
  }
}

void BridgeClass::clearSafetyPins() { _safety_pins.clear(); }

bool BridgeClass::sendConsoleStream(pw::span<const uint8_t> data) {
  if (!_stream || !_hasFlag(FLAG_TX_ENABLED)) return false;
  return _writeHdlcFrame(rpc::RPC_HDLC_ADDRESS_CONSOLE, data);
}

bool BridgeClass::sendLogStream(pw::span<const uint8_t> data) {
  if (!_stream || !_hasFlag(FLAG_TX_ENABLED)) return false;
  return _writeHdlcFrame(rpc::RPC_HDLC_ADDRESS_LOG, data);
}

void BridgeClass::_sendFlowControl(bool xoff) {
  if (!isRpcTxReady()) return;
  if (xoff) {
    PW_LOG_WARN("BRIDGE_FLOW_XOFF");
  } else {
    PW_LOG_INFO("BRIDGE_FLOW_XON");
  }
  rpc_pb_SubscribeRequest req = rpc_pb_SubscribeRequest_init_default;
  if (xoff) {
    (void)systemClient().Xoff(req);
  } else {
    (void)systemClient().Xon(req);
  }
}

void BridgeClass::_onHandshakeTimeout() {
  if (_fsm.isSynchronized()) return;
  enterSafeState();
  _fsm.receive(bridge::fsm::Event::kTimeout);
}

void BridgeClass::_onBaudrateChange() {
  if (_pending_baudrate > 0) {
    if (_hardware_serial) _hardware_serial->begin(_pending_baudrate);
    _pending_baudrate = 0;
    _fsm.receive(bridge::fsm::Event::kBaudrateApplied);
  }
}

pw::Status BridgeClass::_handleSetBaudrate(
    const rpc_pb_SetBaudratePacket& msg) {
  if (msg.baudrate == 0U) return pw::Status::InvalidArgument();
  if (msg.baudrate == _pending_baudrate) return pw::OkStatus();
  _pending_baudrate = msg.baudrate;
  _fsm.receive(bridge::fsm::Event::kBaudrateChange);
  _baudrate_timer.InvokeAfter(MillisecondsToSystemClockDuration(
      bridge::config::BAUDRATE_CHANGE_DELAY_MS));
  return pw::OkStatus();
}

pw::Status BridgeClass::_handleEnterBootloader(
    const rpc_pb_EnterBootloader& msg) {
  if (msg.magic != rpc::RPC_BOOTLOADER_MAGIC) {
    return pw::Status::InvalidArgument();
  }
  _fsm.receive(bridge::fsm::Event::kEnterBootloader);
  if (_fsm.state() != bridge::fsm::StateId::ENTERING_BOOTLOADER) {
    return pw::Status::FailedPrecondition();
  }
  _bootloader_timer.InvokeAfter(
      MillisecondsToSystemClockDuration(bridge::config::BOOTLOADER_DELAY_MS));
  return pw::OkStatus();
}

pw::Status BridgeClass::_handleSetPinMode(const rpc_pb_PinMode& m) {
  if (!isValidDigitalPin(m.pin)) return pw::Status::InvalidArgument();
  const uint8_t pin = static_cast<uint8_t>(m.pin);
  switch (m.mode) {
    case rpc_pb_PinModeType_PIN_INPUT: {
      pw::digital_io::ArduinoDigitalIn input(pin, false);
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kInput);
      return input.Enable();
    }
    case rpc_pb_PinModeType_PIN_INPUT_PULLUP: {
      pw::digital_io::ArduinoDigitalIn input(pin, true);
      g_pin_runtime_modes.set(pin, PinRuntimeMode::kInputPullup);
      return input.Enable();
    }
    case rpc_pb_PinModeType_PIN_OUTPUT: {
      if (!isValidDigitalOutputPin(m.pin)) return pw::Status::InvalidArgument();
      const PinRuntimeMode previous_mode = g_pin_runtime_modes.get(pin);
      const bool initial_active =
          previous_mode == PinRuntimeMode::kInputPullup ||
          previous_mode == PinRuntimeMode::kOutputHigh ||
          previous_mode == PinRuntimeMode::kPwmHigh;
      pw::digital_io::ArduinoDigitalOut output(
          pin, initial_active ? pw::digital_io::State::kActive
                              : pw::digital_io::State::kInactive);
      g_pin_runtime_modes.set(pin, initial_active ? PinRuntimeMode::kOutputHigh
                                                  : PinRuntimeMode::kOutputLow);
      return output.Enable();
    }
    default:
      return pw::Status::InvalidArgument();
  }
}

pw::Status BridgeClass::_handleDigitalWrite(const rpc_pb_DigitalWrite& m) {
  if (!isValidDigitalOutputPin(m.pin)) return pw::Status::InvalidArgument();
  const uint8_t pin = static_cast<uint8_t>(m.pin);
  const bool active = m.value != 0U;
  pw::digital_io::ArduinoDigitalOut output(
      pin, active ? pw::digital_io::State::kActive
                  : pw::digital_io::State::kInactive);
  g_pin_runtime_modes.set(
      pin, active ? PinRuntimeMode::kOutputHigh : PinRuntimeMode::kOutputLow);
  return output.Enable();
}

pw::Status BridgeClass::_handleAnalogWrite(const rpc_pb_AnalogWrite& m) {
  if (!isValidDigitalOutputPin(m.pin)) return pw::Status::InvalidArgument();
  const uint8_t pin = static_cast<uint8_t>(m.pin);
  const uint32_t bounded_duty = m.value > 255U ? 255U : m.value;
  const uint8_t duty = static_cast<uint8_t>(bounded_duty);
  // Pigweed pw_analog models ADC inputs only; Arduino PWM remains the
  // platform-owned output peripheral until an upstream PWM API exists.
  bridge::hal::writePwm(pin, duty);
  g_pin_runtime_modes.set(
      pin, duty == 0U ? PinRuntimeMode::kPwmLow : PinRuntimeMode::kPwmHigh);
  return pw::OkStatus();
}

void BridgeClass::_handlePinSubscribe(
    const rpc_pb_PinSubscribeRequest& m,
    pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>& writer) {
  if (m.enabled && !isValidDigitalPin(m.pin)) {
    (void)writer.Finish(pw::Status::InvalidArgument());
    return;
  }
  if (m.enabled && (m.mode != rpc_pb_PinModeType_PIN_INPUT &&
                    m.mode != rpc_pb_PinModeType_PIN_INPUT_PULLUP &&
                    m.mode != rpc_pb_PinModeType_PIN_OUTPUT)) {
    (void)writer.Finish(pw::Status::InvalidArgument());
    return;
  }
  if (m.enabled && (m.interval_ms > UINT16_MAX || m.hysteresis > UINT16_MAX)) {
    (void)writer.Finish(pw::Status::InvalidArgument());
    return;
  }

  auto it = std::find_if(_pin_subscriptions.begin(), _pin_subscriptions.end(),
                         [&m](const PinSubscription& subscription) {
                           return subscription.pin == m.pin;
                         });
  if (!m.enabled) {
    if (it != _pin_subscriptions.end()) _pin_subscriptions.erase(it);
  } else {
    const bool is_new = it == _pin_subscriptions.end();
    if (is_new) {
      if (_pin_subscriptions.full()) {
        (void)writer.Finish(pw::Status::ResourceExhausted());
        return;
      }
      _pin_subscriptions.push_back(
          {static_cast<uint8_t>(m.pin), 0, 0, 0, 0, 0});
      it = _pin_subscriptions.end() - 1;
    }

    const uint8_t pin = static_cast<uint8_t>(m.pin);
    if (m.mode == rpc_pb_PinModeType_PIN_INPUT ||
        m.mode == rpc_pb_PinModeType_PIN_INPUT_PULLUP) {
      pw::digital_io::ArduinoDigitalIn input(
          pin, m.mode == rpc_pb_PinModeType_PIN_INPUT_PULLUP);
      (void)input.Enable();
      g_pin_runtime_modes.set(pin, m.mode == rpc_pb_PinModeType_PIN_INPUT_PULLUP
                                       ? PinRuntimeMode::kInputPullup
                                       : PinRuntimeMode::kInput);
    }
    it->mode = static_cast<uint8_t>(m.mode);
    it->interval_ms = static_cast<uint16_t>(m.interval_ms);
    it->hysteresis = static_cast<uint16_t>(m.hysteresis);
    it->last_report_ms = 0;
  }

  _pin_stream_writer.emplace(std::move(writer));
  if (_pin_subscriptions.empty()) {
    (void)_pin_stream_writer->Finish(pw::OkStatus());
  }
}

void BridgeClass::_handleLinkSync(const rpc_pb_LinkSync& request,
                                  rpc_pb_LinkSync& response) {
  response = rpc_pb_LinkSync_init_default;
  if (_hasFlag(FLAG_INIT_FATAL)) {
    emitStatus(pw::Status::FailedPrecondition());
    return;
  }
  const bool nonce_valid =
      request.nonce.size == rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  const bool tag_shape_valid =
      _shared_secret.empty()
          ? request.tag.size == 0U
          : request.tag.size == rpc::RPC_HANDSHAKE_TAG_LENGTH;
  if (!nonce_valid || !tag_shape_valid) {
    _clearLinkSession();
    _fsm.receive(bridge::fsm::Event::kHandshakeFailed);
    emitStatus(pw::Status::InvalidArgument());
    return;
  }

  bridge::pb::copy_bytes(response.nonce, request.nonce.bytes,
                         rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  if (!_shared_secret.empty()) {
    if (!rpc::security::handshake_verify_tag(
            pw::span<const uint8_t>(_shared_secret),
            pw::span<const uint8_t>(request.nonce.bytes, request.nonce.size),
            pw::span<const uint8_t>(request.tag.bytes, request.tag.size))) {
      PW_LOG_WARN("BRIDGE_HANDSHAKE_AUTH_FAIL");
      _clearLinkSession();
      _fsm.receive(bridge::fsm::Event::kHandshakeFailed);
      emitStatus(pw::Status::Unauthenticated());
      return;
    }

    // Handshake v2 (ADR-0005): the MCU contributes a never-repeating nonce.
    // The response tag and the session-key salt cover nonce || mcu_nonce, so
    // replaying a recorded host LinkSync yields fresh, different keys.
    const auto host_nonce =
        pw::span<const uint8_t>(request.nonce.bytes, request.nonce.size);
    const auto mcu_nonce = pw::span<uint8_t>(response.mcu_nonce.bytes,
                                             rpc::RPC_HANDSHAKE_NONCE_LENGTH);
    const bool mcu_nonce_ok = bridge::hal::fillLinkNonce(
        pw::span<const uint8_t>(_shared_secret), mcu_nonce);
    const bool response_tag_ok =
        mcu_nonce_ok &&
        rpc::security::handshake_generate_response_tag(
            pw::span<const uint8_t>(_shared_secret), host_nonce,
            pw::span<const uint8_t>(mcu_nonce),
            pw::span<uint8_t>(response.tag.bytes, sizeof(response.tag.bytes)));
    bool session_keys_ok =
        response_tag_ok && rpc::security::derive_session_keys(
                               pw::span<const uint8_t>(_shared_secret),
                               host_nonce, pw::span<const uint8_t>(mcu_nonce),
                               pw::span<uint8_t>(_session_aead_keys.data(),
                                                 _session_aead_keys.size()));
    if (!session_keys_ok) {
      _clearLinkSession();
      _fsm.receive(bridge::fsm::Event::kHandshakeFailed);
      emitStatus(pw::Status::Internal());
      return;
    }
    response.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
    response.mcu_nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
    _tx_aead_counter = 0;
    _rx_aead_counter = 0;
    _session_keys_ready = true;
  } else {
    _clearLinkSession();
  }
  _fsm.receive(bridge::fsm::Event::kHandshakeStart);
  _fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  _setFlag(FLAG_TX_ENABLED, true);
  _handshake_timer.Cancel();
}

void BridgeClass::_handleLinkReset() {
  if (_hasFlag(FLAG_INIT_FATAL)) {
    emitStatus(pw::Status::FailedPrecondition());
    return;
  }
  _clearLinkSession();
  _setFlag(FLAG_TX_ENABLED, true);
  _fsm.receive(bridge::fsm::Event::kReset);
  _notifyObservers(bridge::SystemEvent::UNSYNCHRONIZED);
  _handshake_timer.InvokeAfter(
      MillisecondsToSystemClockDuration(_response_timeout_ms));
}

void BridgeClass::_subscriptionTask() {
  if (!isSynchronized()) return;
  const uint32_t now = bridge::hal::nowMillis();
  for (PinSubscription& sub : _pin_subscriptions) {
    if (now - sub.last_report_ms < sub.interval_ms) continue;
    const uint8_t raw_mode = static_cast<uint8_t>(sub.mode & ~kSubReportedBit);
    const bool reported = (sub.mode & kSubReportedBit) != 0U;
    uint16_t val = 0U;
    if (raw_mode == rpc_pb_PinModeType_PIN_INPUT ||
        raw_mode == rpc_pb_PinModeType_PIN_INPUT_PULLUP) {
      pw::digital_io::ArduinoDigitalIn input(
          sub.pin, raw_mode == rpc_pb_PinModeType_PIN_INPUT_PULLUP, false);
      (void)input.Enable();
      const auto state = input.GetState();
      val = (state.ok() && state.value() == pw::digital_io::State::kActive)
                ? 1U
                : 0U;
    } else {
      pw::analog::ArduinoAnalogInput input(sub.pin,
                                           bridge::config::ADC_MAX_SAMPLE);
      const auto sample =
          input.TryReadUntil(pw::chrono::SystemClock::time_point::max());
      val = sample.ok() ? static_cast<uint16_t>(sample.value()) : 0U;
    }
    const uint16_t diff = (val > sub.last_value)
                              ? static_cast<uint16_t>(val - sub.last_value)
                              : static_cast<uint16_t>(sub.last_value - val);
    if (diff >= sub.hysteresis || !reported) {
      sub.mode = static_cast<uint8_t>(raw_mode | kSubReportedBit);
      sub.last_value = val;
      sub.last_report_ms = now;
      (void)sendPinEvent(sub.pin, val);
    }
  }
}

bool BridgeClass::sendPinEvent(uint8_t pin, uint16_t value) {
  if (!_stream || !_hasFlag(FLAG_TX_ENABLED) || !isSynchronized() ||
      (!_pin_stream_writer || !_pin_stream_writer->active())) {
    return false;
  }
  rpc_pb_PinUpdateEvent evt = rpc_pb_PinUpdateEvent_init_default;
  evt.pin = pin;
  evt.value = value;
  evt.timestamp_micros = bridge::hal::nowMicros();
  return _pin_stream_writer->Write(evt).ok();
}

void BridgeClass::_fillVersion(rpc_pb_VersionResponse& resp) {
  resp.major = rpc::FIRMWARE_VERSION_MAJOR;
  resp.minor = rpc::FIRMWARE_VERSION_MINOR;
  resp.patch = static_cast<uint32_t>(rpc::FIRMWARE_VERSION_PATCH);
}

void BridgeClass::_fillFreeMemory(rpc_pb_FreeMemoryResponse& resp) {
  resp.value = static_cast<uint32_t>(bridge::hal::getFreeMemory());
}

void BridgeClass::_fillCapabilities(rpc_pb_Capabilities& resp) {
  bridge::hal::fillCapabilities(resp);
}
