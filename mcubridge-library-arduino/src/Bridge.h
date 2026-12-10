/**
 * @file Bridge.h
 * @brief Arduino MCU Bridge v2 - MCU-side Pigweed HDLC and RPC library.
 */

#ifndef BRIDGE_H
#define BRIDGE_H

#include <Arduino.h>
#include <stddef.h>
#include <stdint.h>

#ifdef min
#undef min
#endif
#ifdef max
#undef max
#endif
#ifdef abs
#undef abs
#endif
#ifdef round
#undef round
#endif

#include <pw_bytes/span.h>
#include <pw_chrono/system_clock.h>
#include <pw_chrono/system_timer.h>
#include <pw_containers/intrusive_forward_list.h>
#include <pw_containers/vector.h>
#include <pw_function/function.h>
#include <pw_hdlc/decoder.h>
#include <pw_hdlc/rpc_channel.h>
#include <pw_log/log.h>
#include <pw_metric/global.h>
#include <pw_metric/metric.h>
#include <pw_metric/metric_service_pwpb.h>
#include <pw_result/result.h>
#include <pw_status/status.h>
#include <pw_stream/memory_stream.h>
#include <pw_stream/stream.h>
#include <pw_stream_avr/arduino_stream.h>
#include <pw_string/util.h>
#include <pw_tokenizer/hash.h>
#include <pw_tokenizer/tokenize.h>

#include <algorithm>
#include <array>
#include <optional>
#if defined(__xtensa__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wcpp"
#endif
#if defined(ARDUINO) && !defined(MCUBRIDGE_BAZEL_BUILD)
#include <pb.h>
#include <wolfssl.h>
#else
#include <wolfssl/wolfcrypt/settings.h>
#endif
#if defined(__xtensa__)
#pragma GCC diagnostic pop
#endif

// clang-format off
#include <string_view>
// clang-format on

#include <pw_rpc/channel.h>
#include <pw_rpc/client.h>
#include <pw_rpc/nanopb/client_reader_writer.h>
#include <pw_rpc/nanopb/server_reader_writer.h>
#include <pw_rpc/packet_meta.h>
#include <pw_rpc/server.h>
#include <pw_span/span.h>
#include <pw_transfer/client.h>
#include <pw_transfer/handler.h>
#include <pw_transfer/transfer.h>
#include <pw_transfer/transfer_thread.h>

#include "config/bridge_config.h"
#include "fsm/bridge_fsm.h"
#include "hal/hal.h"
#include "protocol/mcu_wire.pb.h"
#include "protocol/mcu_wire.rpc.pb.h"
#include "protocol/rpc_protocol.h"

namespace bridge {

enum class SystemEvent : uint8_t {
  SAFE_STATE_ENTERED = 0,
  SYNCHRONIZED = 1,
  UNSYNCHRONIZED = 2
};

class BridgeObserver : public pw::IntrusiveForwardList<BridgeObserver>::Item {
 public:
  virtual ~BridgeObserver() { unlist(); }
  virtual void notification(SystemEvent event) {
    if (event == SystemEvent::SAFE_STATE_ENTERED ||
        event == SystemEvent::UNSYNCHRONIZED) {
      onLost();
    }
  }
  virtual void onLost() {}
};

namespace pb {
inline void copy_string(char* dst, size_t dst_cap, std::string_view src) {
  if (dst_cap == 0) return;
  if (src.data() == nullptr || src.empty()) {
    dst[0] = '\0';
    return;
  }
  (void)pw::string::Copy(pw::string::ClampedCString(src.data(), src.size()),
                         pw::span<char>(dst, dst_cap));
}

template <typename PbBytesField>
inline void copy_bytes(PbBytesField& dst, pw::span<const uint8_t> src) {
  const size_t len = std::min(src.size(), sizeof(dst.bytes));
  std::copy_n(src.data(), len, dst.bytes);
  dst.size = static_cast<pb_size_t>(len);
}

template <typename PbBytesField>
inline void copy_bytes(PbBytesField& dst, const uint8_t* src, size_t size) {
  const size_t len = std::min(size, sizeof(dst.bytes));
  std::copy_n(src, len, dst.bytes);
  dst.size = static_cast<pb_size_t>(len);
}
}  // namespace pb

}  // namespace bridge

class BridgeClass {
 public:
  class AeadRpcChannelOutput final : public pw::hdlc::RpcChannelOutput {
   public:
    explicit AeadRpcChannelOutput(BridgeClass& bridge)
        : pw::hdlc::RpcChannelOutput(bridge._arduino_stream,
                                     rpc::RPC_HDLC_ADDRESS_RPC, "mcu-serial"),
          bridge_(bridge) {}

    size_t MaximumTransmissionUnit() override {
      return bridge::config::RX_BUFFER_SIZE - rpc::RPC_AEAD_COUNTER_SIZE -
             rpc::RPC_AEAD_TAG_SIZE;
    }
    pw::Status Send(pw::ConstByteSpan packet) override;

   private:
    BridgeClass& bridge_;
  };

  explicit BridgeClass(Stream& stream);
  // Hardware UARTs are identified by type (overload resolution), never by
  // comparing against global port objects: taking &Serial1 forces the linker
  // to keep that port and its RX/TX buffers even when the sketch never uses it.
  explicit BridgeClass(HardwareSerial& serial);
  ~BridgeClass();

  void setStream(Stream& stream);
  void setStream(HardwareSerial& serial);
  void begin(uint32_t baudrate = 0, const char* secret = nullptr);
  void process();
  bool isSynchronized() const;
  bool awaitSynchronization(
      uint32_t timeout_ms = bridge::config::SYNC_TIMEOUT_MS,
      uint32_t poll_delay_ms = 2);
  bool isPostPassed() const { return _hasFlag(FLAG_POST_PASSED); }
  uint32_t getWcetMaxMicros() const { return _wcet_max_micros; }
  void resetWcetStats();

  void enterSafeState();

  using SafetyPinState = bridge::hal::SafetyPinState;
  struct SafetyPinEntry {
    uint8_t pin;
    SafetyPinState state;
  };
  void registerSafetyPin(uint8_t pin, SafetyPinState state);
  void clearSafetyPins();
  void setWatchdogTimeout(uint32_t timeout_ms) {
    _watchdog_timeout_ms = timeout_ms;
  }
  uint32_t getWatchdogTimeout() const { return _watchdog_timeout_ms; }

  using StatusHandler =
      pw::InlineFunction<void(pw::Status, pw::span<const uint8_t>),
                         2U * sizeof(void*)>;
  void onStatus(StatusHandler&& handler) {
    _status_handler = static_cast<decltype(handler)&&>(handler);
  }

  void emitStatus(pw::Status s, pw::span<const uint8_t> p = {}) {
    if (_status_handler != nullptr) {
      _status_handler(s, p);
    }
  }

  void emitStatus(pw::Status s, std::string_view p) {
    emitStatus(s, pw::span<const uint8_t>(
                      reinterpret_cast<const uint8_t*>(p.data()), p.size()));
  }

  [[nodiscard]] bool sendPinEvent(uint8_t pin, uint16_t value);

  template <uint16_t ValidCount = 1, typename Debouncer>
  [[nodiscard]] bool sendDebouncedPinEvent(uint8_t pin, bool raw_state,
                                           Debouncer& debouncer) {
    (void)ValidCount;
    if (debouncer.add(raw_state)) {
      return sendPinEvent(pin, debouncer.is_set() ? 1U : 0U);
    }
    return true;
  }

  [[nodiscard]] bool sendConsoleStream(pw::span<const uint8_t> data);
  [[nodiscard]] bool sendLogStream(pw::span<const uint8_t> data);

  [[nodiscard]] bool isRpcTxReady() const {
    return _hasFlag(FLAG_TX_ENABLED) &&
           (_shared_secret.empty() || _session_keys_ready);
  }

  rpc::pb::pw_rpc::nanopb::DataStoreService::Client dataStoreClient() {
    return {_rpc_client, 1};
  }

  rpc::pb::pw_rpc::nanopb::ProcessService::Client processClient() {
    return {_rpc_client, 1};
  }

  rpc::pb::pw_rpc::nanopb::MailboxService::Client mailboxClient() {
    return {_rpc_client, 1};
  }

  rpc::pb::pw_rpc::nanopb::FileSystemService::Client fileSystemClient() {
    return {_rpc_client, 1};
  }

  rpc::pb::pw_rpc::nanopb::SystemService::Client systemClient() {
    return {_rpc_client, 1};
  }

  // Upstream pw_transfer endpoints share one Thread<1, 1>.
  // On AVR, the cooperative role arbiter permits client/server transfers
  // sequentially.
  pw::transfer::Client& transferClient() { return _transfer_client; }
  pw::transfer::TransferService& transferService() { return _transfer_service; }

  void _onBaudrateChange();
  void _onHandshakeTimeout();

  static pw::Status _handleSetPinMode(const rpc_pb_PinMode& m);
  static pw::Status _handleDigitalWrite(const rpc_pb_DigitalWrite& m);
  static pw::Status _handleAnalogWrite(const rpc_pb_AnalogWrite& m);

  void _handlePinSubscribe(
      const rpc_pb_PinSubscribeRequest& m,
      pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>& writer);
  void _handleLinkSync(const rpc_pb_LinkSync& request,
                       rpc_pb_LinkSync& response);
  void _handleLinkReset();
  void _handleSetBaudrate(const rpc_pb_SetBaudratePacket& msg);
  void _handleEnterBootloader(const rpc_pb_EnterBootloader& msg);

  static void _fillVersion(rpc_pb_VersionResponse& resp);
  static void _fillFreeMemory(rpc_pb_FreeMemoryResponse& resp);
  static void _fillCapabilities(rpc_pb_Capabilities& resp);

 protected:
  void _initializeRuntime();
  void _unregisterRpcServices();
  void _initObservers();
  void _clearObservers();
  void _notifyObservers(bridge::SystemEvent event);
  pw::ByteSpan _mutableHdlcFrameData(const pw::hdlc::Frame& frame);
  void _handleReceivedHdlcFrame(const pw::hdlc::Frame& frame);
  bool _writeHdlcFrame(uint64_t address, pw::span<const uint8_t> data,
                       bool plaintext = false);
  bool _writeEncryptedHdlcFrame(uint64_t address, pw::span<const uint8_t> data);
  bool _decryptHdlcFrame(uint64_t address, pw::span<uint8_t> envelope,
                         pw::span<uint8_t>& plaintext);
  void _clearLinkSession();

  static constexpr size_t kMaxRpcRequestPacketSize =
      rpc::MAX_PAYLOAD_SIZE + 32U;

  Stream* _stream = nullptr;
  HardwareSerial* _hardware_serial = nullptr;
  avr_port::ArduinoStream _arduino_stream;
  // Match DecoderBuffer's storage size while retaining mutable ownership in
  // BridgeClass for in-place AEAD decryption and plaintext zeroization.
  std::array<pw::ByteSpan::element_type, bridge::config::RX_BUFFER_SIZE>
      _hdlc_rx_storage{};
  // Encrypted RPC output is streamed through Pigweed's HDLC encoder; no
  // frame-sized ciphertext staging buffer is needed in SRAM.
  pw::hdlc::Decoder _hdlc_decoder;
  AeadRpcChannelOutput _aead_rpc_channel_output;
  pw::rpc::Channel _rpc_channel;
  pw::rpc::Client _rpc_client;
  pw::rpc::Server _rpc_server;
  static constexpr size_t kTransferChunkBufferSize = 64;
  // The encode buffer holds the outgoing RPC packet and must be larger than
  // the chunk staging buffer. Use the complete configured receive-frame size.
  static constexpr size_t kTransferEncodeBufferSize =
      bridge::config::RX_BUFFER_SIZE;
  static_assert(bridge::config::RX_BUFFER_SIZE >=
                    kMaxRpcRequestPacketSize + rpc::RPC_AEAD_COUNTER_SIZE +
                        rpc::RPC_AEAD_TAG_SIZE,
                "RX buffer must hold a maximum encrypted RPC packet");
  static_assert(kTransferEncodeBufferSize > kTransferChunkBufferSize,
                "pw_transfer encode buffer must exceed its chunk buffer");
  std::array<pw::ByteSpan::element_type, kTransferChunkBufferSize>
      _transfer_chunk_storage{};
  // Keep transfer encoding storage separate from HDLC RX storage. Processing
  // an inbound RPC packet can synchronously emit a pw_transfer reply while the
  // received frame still occupies the decoder buffer.
  std::array<pw::ByteSpan::element_type, kTransferEncodeBufferSize>
      _transfer_encode_storage{};
  pw::transfer::Thread<1, 1> _transfer_thread;
  pw::transfer::TransferService _transfer_service;
  pw::transfer::Client _transfer_client;
  // Upstream Pigweed timers use the Port's fixed-allocation cooperative
  // SystemTimer backend. They are polled from BridgeClass::process().
  pw::chrono::SystemTimer _baudrate_timer;
  pw::chrono::SystemTimer _bootloader_timer;
  pw::chrono::SystemTimer _handshake_timer;
  std::optional<pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>>
      _pin_stream_writer;
  bool _rpc_services_registered{false};
  bool _rpc_plaintext_response{false};

  StatusHandler _status_handler;
  uint32_t _pending_baudrate = 0;
  uint32_t _response_timeout_ms = rpc::RPC_HANDSHAKE_RESPONSE_TIMEOUT_MAX_MS;

  pw::Vector<uint8_t, 64> _shared_secret;
  // Contiguous RX||TX session keys let HKDF write directly into final storage.
  std::array<uint8_t, rpc::RPC_AEAD_KEY_SIZE * 2U> _session_aead_keys{};
  uint64_t _tx_aead_counter{0};
  uint64_t _rx_aead_counter{0};
  bool _session_keys_ready{false};
  bridge::fsm::BridgeFsm _fsm;
  pw::IntrusiveForwardList<bridge::BridgeObserver> _observers;

  void _watchdogTask();
  void _serialTask();
  static void _timerTask();
  void _subscriptionTask();
  void _sendFlowControl(bool xoff);
  void _emitStackWatermarkLog();

  enum StateFlags : uint8_t {
    FLAG_POST_PASSED = 0,
    FLAG_TX_ENABLED = 1,
    FLAG_SERIAL_XOFF = 2,
    FLAG_COUNT = 3
  };

  bool _hasFlag(StateFlags flag) const {
    return (_state_flags & static_cast<uint8_t>(1U << flag)) != 0U;
  }
  void _setFlag(StateFlags flag, bool enabled) {
    const uint8_t mask = static_cast<uint8_t>(1U << flag);
    if (enabled) {
      _state_flags |= mask;
    } else {
      _state_flags &= static_cast<uint8_t>(~mask);
    }
  }

  uint32_t _last_reported_stack_used = 0;
  uint8_t _state_flags{0};
  uint32_t _wcet_max_micros = 0;

  // The vector contains active subscriptions only; disabling one erases it.
  struct PinSubscription {
    uint8_t pin{0};
    uint8_t mode{0};
    uint16_t interval_ms{0};
    uint16_t hysteresis{0};
    uint16_t last_value{0};
    uint32_t last_report_ms{0};
  };
  static_assert(sizeof(PinSubscription) == 12U,
                "PinSubscription layout must remain compact");
  pw::Vector<SafetyPinEntry, bridge::config::MAX_SAFETY_PINS> _safety_pins;
  pw::Vector<PinSubscription, bridge::config::MAX_PIN_SUBSCRIPTIONS>
      _pin_subscriptions;
  uint32_t _watchdog_timeout_ms{0};
  uint32_t _last_rx_ms{0};
};

#ifndef BRIDGE_NO_GLOBAL_EXTERN
extern BridgeClass Bridge;
#endif

#endif  // BRIDGE_H
