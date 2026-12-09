#ifndef BRIDGE_TEST_INTERFACE_H
#define BRIDGE_TEST_INTERFACE_H

#ifndef BRIDGE_ENABLE_TEST_INTERFACE
#define BRIDGE_ENABLE_TEST_INTERFACE
#endif

#include <pw_rpc/internal/packet.h>
#include <array>
#include <algorithm>
#include <pw_span/span.h>

#include "Bridge.h"
#include "security/security.h"

namespace bridge::test {

class TestAccessor : public BridgeClass {
 public:
  explicit TestAccessor(Stream& s) : BridgeClass(s) {}

  static TestAccessor& create(BridgeClass& b) {
    return static_cast<TestAccessor&>(b);
  }

  void setSynchronized() {
    _fsm.receive(bridge::fsm::Event::kHandshakeStart);
    _fsm.receive(bridge::fsm::Event::kHandshakeComplete);
    _setFlag(FLAG_TX_ENABLED, true);
  }

  bool isFault() const {
    return _fsm.state() == bridge::fsm::StateId::FAULT;
  }
  bridge::fsm::StateId get_state_id() const { return _fsm.state(); }
  bool isUnsynchronized() const {
    return _fsm.state() == bridge::fsm::StateId::UNSYNCHRONIZED;
  }
  bool getStartupStabilizing() const {
    return _fsm.state() == bridge::fsm::StateId::STARTUP;
  }

  void trigger(bridge::fsm::Event event) { _fsm.receive(event); }

  bool isSharedSecretEmpty() const { return _shared_secret.empty(); }
  bool isTxEnabled() const { return _hasFlag(FLAG_TX_ENABLED); }
  void setTxEnabled(bool enabled) { _setFlag(FLAG_TX_ENABLED, enabled); }
  void setSharedSecret(pw::span<const uint8_t> secret) {
    _shared_secret.assign(secret.begin(), secret.end());
  }

  void computeHandshakeTag(const uint8_t* nonce_ptr, size_t len,
                           uint8_t* tag_out) {
    if (_shared_secret.empty()) return;
    std::array<uint8_t, rpc::RPC_HANDSHAKE_TAG_LENGTH> out_tag = {};
    if (rpc::security::handshake_generate_tag(
            pw::span<const uint8_t>(_shared_secret),
            pw::span<const uint8_t>(nonce_ptr, len),
            pw::span<uint8_t>(out_tag))) {
      std::copy_n(out_tag.begin(), out_tag.size(), tag_out);
    }
  }

  void onHandshakeTimeout() { _onHandshakeTimeout(); }

  void invokeHdlcFrameReceived(const pw::hdlc::Frame& frame) {
    _handleReceivedHdlcFrame(frame);
  }

  void feedHdlcByte(uint8_t b) {
    auto res =
        _hdlc_decoder.Process(static_cast<pw::ByteSpan::element_type>(b));
    if (res.ok()) {
      _handleReceivedHdlcFrame(res.value());
    }
  }

  void feedHdlcBytes(pw::span<const uint8_t> data) {
    for (uint8_t b : data) {
      feedHdlcByte(b);
    }
  }

  void invokeRpcResponse(const pw::rpc::internal::Packet& pkt) {
    pw::rpc::internal::Packet copy = pkt;
    if (copy.channel_id() == 0) {
      copy.set_channel_id(1);
    }
    uint8_t buf[bridge::config::RX_BUFFER_SIZE];
    auto res = copy.Encode(pw::as_writable_bytes(pw::span(buf)));
    if (res.ok()) {
      (void)_rpc_client.ProcessPacket(res.value());
    }
  }

  void setPendingBaudrate(uint32_t b) { _pending_baudrate = b; }
  uint32_t pendingBaudrate() const { return _pending_baudrate; }
  void onBaudrateChange() { _onBaudrateChange(); }
  void invokeWatchdog() { _watchdogTask(); }
  void invokeSerialTask() { _serialTask(); }
  void invokeTimerTask() { _timerTask(); }
  bool isSerialXoffSent() const { return _hasFlag(FLAG_SERIAL_XOFF); }
  void invokeSendFlowControl(bool xoff) { _sendFlowControl(xoff); }

  static pw::chrono::SystemClock::duration SystemClockDurationFromMilliseconds(
      uint32_t milliseconds) {
    using Duration = pw::chrono::SystemClock::duration;
    constexpr uint64_t kNumerator = Duration::period::den;
    constexpr uint64_t kDenominator = 1000ULL * Duration::period::num;
    const uint64_t ticks =
        (static_cast<uint64_t>(milliseconds) * kNumerator + kDenominator -
         1U) /
        kDenominator;
    return Duration(static_cast<Duration::rep>(ticks));
  }
  void startTimersForCoverage() {
    _handshake_timer.InvokeAfter(
        SystemClockDurationFromMilliseconds(_response_timeout_ms));
    _baudrate_timer.InvokeAfter(SystemClockDurationFromMilliseconds(
        bridge::config::BAUDRATE_CHANGE_DELAY_MS));
  }
  void startBootloaderTimerForCoverage() {
    _bootloader_timer.InvokeAfter(SystemClockDurationFromMilliseconds(
        bridge::config::BOOTLOADER_DELAY_MS));
  }
  void advanceTimerClock(uint32_t delta_ms) {
    ::delay(delta_ms);
    _timerTask();
  }
  void setSerialTaskXoffSent(bool value) { _setFlag(FLAG_SERIAL_XOFF, value); }
  void setHardwareSerial(HardwareSerial* serial) { _hardware_serial = serial; }
  HardwareSerial* hardwareSerial() const { return _hardware_serial; }

  void clearSynchronized() { _fsm.receive(bridge::fsm::Event::kReset); }
  void clearSharedSecret() { _shared_secret.clear(); }

  bool invokeWriteHdlcFrame(uint64_t address,
                          pw::span<const uint8_t> data,
                          bool plaintext = false) {
    return _writeHdlcFrame(address, data, plaintext);
  }

  bool invokeWriteEncryptedHdlcFrame(uint64_t address,
                                     pw::span<const uint8_t> data) {
    return _writeEncryptedHdlcFrame(address, data);
  }

  void setNullStream() { _stream = nullptr; }
  void setLastRxMs(uint32_t ms) { _last_rx_ms = ms; }
  void invokeSubscriptionTask() { _subscriptionTask(); }
  void invokeInitializeRuntime() { _initializeRuntime(); }

  void setSubscriptionLastValue(size_t idx, uint16_t val) {
    if (idx < _pin_subscriptions.size()) {
      _pin_subscriptions[idx].last_value = val;
    }
  }
  void setSubscriptionLastReportMs(size_t idx, uint32_t ms) {
    if (idx < _pin_subscriptions.size()) {
      _pin_subscriptions[idx].last_report_ms = ms;
    }
  }
  // Last value reported for a subscribed pin, or -1 when the pin is not
  // subscribed.
  int32_t subscriptionLastValueForPin(uint8_t pin) const {
    for (const auto& sub : _pin_subscriptions) {
      if (sub.pin == pin) return static_cast<int32_t>(sub.last_value);
    }
    return -1;
  }
  void setSubscriptionActive(size_t idx, bool active) {
    if (active || idx >= _pin_subscriptions.size()) return;
    _pin_subscriptions.erase(_pin_subscriptions.begin() +
                             static_cast<ptrdiff_t>(idx));
  }

  void setIdle() {
    if (!_fsm.is_started()) _fsm.start();
    _fsm.receive(bridge::fsm::Event::kReset);
  }

  bool isSessionKeysReady() const { return _session_keys_ready; }
  void setSessionKeysReady(bool ready) { _session_keys_ready = ready; }
  void setTxAeadCounter(uint64_t c) { _tx_aead_counter = c; }
  void setRxAeadCounter(uint64_t c) { _rx_aead_counter = c; }
  pw::span<const uint8_t> rxAeadKey() const {
    return pw::span<const uint8_t>(_session_aead_keys.data(),
                                   rpc::RPC_AEAD_KEY_SIZE);
  }
  pw::span<const uint8_t> txAeadKey() const {
    return pw::span<const uint8_t>(
        _session_aead_keys.data() + rpc::RPC_AEAD_KEY_SIZE,
        rpc::RPC_AEAD_KEY_SIZE);
  }
  bool invokeDecryptHdlcFrame(uint64_t address,
                              pw::span<uint8_t> envelope,
                              pw::span<uint8_t>& plaintext) {
    return _decryptHdlcFrame(address, envelope, plaintext);
  }

  pw::ByteSpan mutableHdlcFrameData(const pw::hdlc::Frame& frame) {
    return _mutableHdlcFrameData(frame);
  }

  pw::Result<pw::hdlc::Frame> processHdlcByte(uint8_t byte) {
    return _hdlc_decoder.Process(static_cast<pw::ByteSpan::element_type>(byte));
  }
  pw::Status invokeChannelSend(pw::ConstByteSpan packet) {
    return _aead_rpc_channel_output.Send(packet);
  }
};

}  // namespace bridge::test

#endif
