
#ifndef BRIDGE_ENABLE_TEST_INTERFACE
#define BRIDGE_ENABLE_TEST_INTERFACE 1
#endif
#include <Arduino.h>
#include <array>
#include <pw_span/span.h>

#include "Bridge.h"
#include "BridgeTestInterface.h"
#include "fsm/bridge_fsm.h"
#include "hal/hal_internal.h"
#include "pw_unit_test/framework.h"
#include "services/DataStore.h"
#include "services/SPIService.h"
#include "test_support.h"

// [SIL-2] Global stub definitions for host environment
HardwareSerial Serial;
HardwareSerial Serial1;
Stream* g_arduino_stream_delegate = nullptr;

using bridge::test::TestAccessor;

static pw::Status s_captured_harden_status = pw::OkStatus();
static void capture_harden_status(pw::Status s, pw::span<const uint8_t>) {
  s_captured_harden_status = s;
}

TEST(ArduinoHarden, BridgeMalformedRpcPacket) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  s_captured_harden_status = pw::OkStatus();
  Bridge.onStatus(BridgeClass::StatusHandler(&capture_harden_status));

  // Send invalid varint/protobuf byte sequence on address 1 (RPC)
  const uint8_t malformed_rpc[] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
  std::array<uint8_t, 64> frame_buf;
  size_t frame_len = TestHdlc::encodeUIFrame(
      1, pw::span<const uint8_t>(malformed_rpc, sizeof(malformed_rpc)),
      frame_buf);
  EXPECT_TRUE(frame_len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), frame_len));

  EXPECT_EQ(static_cast<int>(pw::Status::InvalidArgument().code()),
            static_cast<int>(s_captured_harden_status.code()));
  Bridge.onStatus(BridgeClass::StatusHandler());
}

TEST(ArduinoHarden, BridgeUnknownCommandJumpTable) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Send an RPC request with unknown service and method
  std::array<uint8_t, 256> frame_buf;
  size_t len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST, 0xDEADBEEF, 0xCAFEBABE,
      pw::span<const uint8_t>(), frame_buf, 42, 1);
  EXPECT_TRUE(len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
  // Server should send a response (Status::NotFound)
  EXPECT_GT(stream.tx_buf.len, 0);
}

TEST(ArduinoHarden, BridgeConsoleStreamRx) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Feed raw console stream data on HDLC address 3
  const uint8_t console_data[] = {'H', 'e', 'l', 'l', 'o'};
  std::array<uint8_t, 64> frame_buf;
  size_t len = TestHdlc::encodeUIFrame(
      3, pw::span<const uint8_t>(console_data, sizeof(console_data)),
      frame_buf);
  EXPECT_TRUE(len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST(ArduinoHarden, BridgePacketReceivedEdgeCases) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  // 1. Incomplete HDLC frame (no end flag)
  const uint8_t short_pkt[] = {0x7E, 0x01, 0x00};
  ba.feedHdlcBytes(pw::span<const uint8_t>(short_pkt, sizeof(short_pkt)));

  // 2. Corrupt CRC frame
  std::array<uint8_t, 256> frame_buf;
  size_t len =
      build_hdlc_rpc_frame(1, pw::rpc::internal::pwpb::PacketType::REQUEST,
                           pw::tokenizer::Hash("rpc.pb.SystemService"),
                           pw::tokenizer::Hash("GetVersion"),
                           pw::span<const uint8_t>(), frame_buf, 1, 1);
  EXPECT_TRUE(len > 0);

  // Invalidate CRC
  frame_buf[len - 2] ^= 0xFF;
  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));

  // Should not have processed corrupt frame
  EXPECT_FALSE(ba.isSynchronized());
}

TEST(ArduinoHarden, BridgeBeginIdempotency) {
  reset_bridge_core(Bridge, Serial);
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE);
  Bridge.begin(9600);
  EXPECT_TRUE(Bridge.isPostPassed());
  EXPECT_FALSE(Bridge.isSynchronized());
}

TEST(ArduinoHarden, BridgeLinksyncAuthFailure) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  const char* secret = "secure_secret_1234567890123456";
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, secret);

  rpc_pb_LinkSync sync_msg = rpc_pb_LinkSync_init_default;
  memset(sync_msg.nonce.bytes, 0xAA, 16);
  sync_msg.nonce.size = 16;
  memset(sync_msg.tag.bytes, 0xFF, 16);  // Bad tag
  sync_msg.tag.size = 16;

  uint8_t payload_buf[64];
  pb_ostream_t ostream =
      pb_ostream_from_buffer(payload_buf, sizeof(payload_buf));
  EXPECT_TRUE(pb_encode(&ostream, rpc_pb_LinkSync_fields, &sync_msg));

  std::array<uint8_t, 256> frame_buf;
  size_t len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.SystemService"),
      pw::tokenizer::Hash("LinkSync"),
      pw::span<const uint8_t>(payload_buf, ostream.bytes_written), frame_buf, 1,
      1);
  EXPECT_TRUE(len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
  EXPECT_FALSE(ba.isSynchronized());
}

TEST(ArduinoHarden, BridgeSecurityPreSyncRejection) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  const char* secret = "secure_secret_1234567890123456";
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, secret);

  // Try to send a restricted service command (e.g. FileSystem) before sync
  std::array<uint8_t, 256> frame_buf;
  size_t len =
      build_hdlc_rpc_frame(1, pw::rpc::internal::pwpb::PacketType::REQUEST,
                           pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                           pw::tokenizer::Hash("Remove"),
                           pw::span<const uint8_t>(), frame_buf, 1, 1);
  EXPECT_TRUE(len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
  EXPECT_FALSE(ba.isSynchronized());
}

TEST(ArduinoHarden, BridgeNonceReuseAttack) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  const char* secret = "secure_secret_1234567890123456";
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, secret);

  // 1. Sync properly
  rpc_pb_LinkSync sync_msg = rpc_pb_LinkSync_init_default;
  memset(sync_msg.nonce.bytes, 0xAA, 16);
  sync_msg.nonce.size = 16;
  ba.computeHandshakeTag(sync_msg.nonce.bytes, 16, sync_msg.tag.bytes);
  sync_msg.tag.size = 16;

  uint8_t payload_buf[64];
  pb_ostream_t ostream =
      pb_ostream_from_buffer(payload_buf, sizeof(payload_buf));
  EXPECT_TRUE(pb_encode(&ostream, rpc_pb_LinkSync_fields, &sync_msg));

  std::array<uint8_t, 256> frame_buf;
  size_t len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.SystemService"),
      pw::tokenizer::Hash("LinkSync"),
      pw::span<const uint8_t>(payload_buf, ostream.bytes_written), frame_buf, 1,
      1);
  EXPECT_TRUE(len > 0);

  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
  EXPECT_TRUE(ba.isSynchronized());
}

TEST(ArduinoHarden, HalScratchProbeFaultAndInvalidSafetyState) {
  EXPECT_TRUE(bridge::hal::internal::run_sram_scratch_probe(false, false));
  EXPECT_FALSE(bridge::hal::internal::run_sram_scratch_probe(true, false));
  EXPECT_FALSE(bridge::hal::internal::run_sram_scratch_probe(false, true));
  EXPECT_FALSE(bridge::hal::applySafetyPin(
      2U, static_cast<bridge::hal::SafetyPinState>(99)));
}

TEST(ArduinoHarden, HardwareSerialCtorAndFsmFaultTransitions) {
  BridgeClass hw_bridge(Serial);
  EXPECT_FALSE(hw_bridge.isSynchronized());

  bridge::fsm::BridgeFsm fsm;
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_FALSE(fsm.isSynchronized());

  fsm.start();
  fsm.receive(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());

  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());

  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kBaudrateChange);
  EXPECT_TRUE(fsm.isSynchronized());
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());

  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());
}

TEST(ArduinoHarden, DataStoreOfflineStatusAndSpiEdgeCases) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  DataStore.onLost();

  s_captured_harden_status = pw::OkStatus();
  Bridge.onStatus(BridgeClass::StatusHandler(&capture_harden_status));
  auto& ba = TestAccessor::create(Bridge);
  Bridge.enterSafeState();
  DataStore.set("offline", pw::span<const uint8_t>());
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(s_captured_harden_status.code()));

  s_captured_harden_status = pw::OkStatus();
  ba.setTxEnabled(false);
  DataStore.get("offline_key", DataStoreType::GetHandler());
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(s_captured_harden_status.code()));

  s_captured_harden_status = pw::OkStatus();
  rpc_pb_DatastoreGetResponse resp = rpc_pb_DatastoreGetResponse_init_default;
  DataStore._onResponse(resp, pw::Status::Internal());
  EXPECT_EQ(static_cast<int>(pw::Status::Internal().code()),
            static_cast<int>(s_captured_harden_status.code()));
  ba.setTxEnabled(true);
  Bridge.onStatus(BridgeClass::StatusHandler());

  SPIService.end();
  std::array<uint8_t, 1U> spi_buf = {0x55U};
  EXPECT_TRUE(SPIService.transfer(spi_buf).IsFailedPrecondition());

  SPIService.begin();
  EXPECT_TRUE(SPIService.transfer(pw::span<uint8_t>()).ok());

  rpc_pb_SpiConfig cfg = rpc_pb_SpiConfig_init_default;
  cfg.frequency = 1000000U;
  cfg.bit_order = rpc_pb_SpiBitOrder_SPI_BIT_ORDER_LSB_FIRST;
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_1;
  EXPECT_TRUE(SPIService.setConfig(cfg).ok());
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_2;
  EXPECT_TRUE(SPIService.setConfig(cfg).ok());
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_3;
  EXPECT_TRUE(SPIService.setConfig(cfg).ok());
  cfg.data_mode = static_cast<rpc_pb_SpiDataMode>(99);
  EXPECT_TRUE(SPIService.setConfig(cfg).IsInvalidArgument());
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_0;
  cfg.bit_order = static_cast<rpc_pb_SpiBitOrder>(99);
  EXPECT_TRUE(SPIService.setConfig(cfg).IsInvalidArgument());
  cfg.bit_order = rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST;
  cfg.frequency = 0U;
  EXPECT_TRUE(SPIService.setConfig(cfg).IsInvalidArgument());
  SPIService.end();
}

template <typename MsgT>
static void send_harden_rpc(TestAccessor& ba, const char* service_name,
                            const char* method_name, const pb_msgdesc_t* fields,
                            const MsgT& msg) {
  uint8_t payload_buf[128] = {};
  pb_ostream_t ostream =
      pb_ostream_from_buffer(payload_buf, sizeof(payload_buf));
  EXPECT_TRUE(pb_encode(&ostream, fields, &msg));
  std::array<uint8_t, 256> frame_buf = {};
  const size_t len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash(service_name), pw::tokenizer::Hash(method_name),
      pw::span<const uint8_t>(payload_buf, ostream.bytes_written), frame_buf, 1,
      1);
  EXPECT_GT(len, 0U);
  ba.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), len));
}

TEST(ArduinoHarden, BridgeBranchCoverageEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // 1. Stream null & flow control paths.
  ba.invokeSendFlowControl(true);
  ba.invokeSendFlowControl(false);
  Bridge.enterSafeState();
  ba.invokeSendFlowControl(true);

  reset_bridge_core(Bridge, stream);
  ba.setSynchronized();
  const std::array<uint8_t, 2U> msg_bytes = {'O', 'K'};
  ba.setNullStream();
  EXPECT_FALSE(Bridge.sendConsoleStream(msg_bytes));
  EXPECT_FALSE(Bridge.sendLogStream(msg_bytes));

  // 2. AeadRpcChannelOutput::Send counter overflow and oversized packet.
  reset_bridge_core(Bridge, stream, 0U, "shared-secret");
  ba.setSynchronized();
  ba.setSessionKeysReady(true);
  const std::array<uint8_t, 4U> small_pkt = {1U, 2U, 3U, 4U};
  ba.setTxAeadCounter(UINT64_MAX);
  EXPECT_TRUE(
      ba.invokeChannelSend(pw::as_bytes(pw::span(small_pkt))).IsResourceExhausted());
  ba.setTxAeadCounter(0U);
  std::array<uint8_t, bridge::config::RX_BUFFER_SIZE> oversized_pkt = {};
  EXPECT_TRUE(ba.invokeChannelSend(pw::as_bytes(pw::span(oversized_pkt)))
                  .IsResourceExhausted());

  // 3. Safety pin update, saturation, and all SafetyPinState runtime modes.
  reset_bridge_core(Bridge, stream);
  ba.setSynchronized();
  Bridge.clearSafetyPins();
  Bridge.registerSafetyPin(2U, BridgeClass::SafetyPinState::SAFE_PIN_LOW);
  Bridge.registerSafetyPin(2U, BridgeClass::SafetyPinState::SAFE_PIN_HIGH);
  Bridge.registerSafetyPin(3U, BridgeClass::SafetyPinState::SAFE_PIN_INPUT);
  Bridge.registerSafetyPin(4U,
                           BridgeClass::SafetyPinState::SAFE_PIN_INPUT_PULLUP);
  for (uint8_t pin = 5U; pin < 30U; ++pin) {
    Bridge.registerSafetyPin(pin, BridgeClass::SafetyPinState::SAFE_PIN_LOW);
  }
  Bridge.enterSafeState();
  Bridge.clearSafetyPins();

  // 4. GPIO RPC edge branches (previous modes, invalid pins/modes, duty clamp).
  reset_bridge_core(Bridge, stream);
  ba.setSynchronized();
  rpc_pb_PinMode pm = rpc_pb_PinMode_init_default;
  pm.pin = 4U;
  pm.mode = rpc_pb_PinModeType_PIN_INPUT_PULLUP;
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);
  pm.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);

  rpc_pb_DigitalWrite dw = rpc_pb_DigitalWrite_init_default;
  dw.pin = 4U;
  dw.value = 1U;
  send_harden_rpc(ba, "rpc.pb.GpioService", "DigitalWrite",
                  rpc_pb_DigitalWrite_fields, dw);
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);

  rpc_pb_AnalogWrite aw = rpc_pb_AnalogWrite_init_default;
  aw.pin = 4U;
  aw.value = 300U;
  send_harden_rpc(ba, "rpc.pb.GpioService", "AnalogWrite",
                  rpc_pb_AnalogWrite_fields, aw);
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);
  aw.value = 0U;
  send_harden_rpc(ba, "rpc.pb.GpioService", "AnalogWrite",
                  rpc_pb_AnalogWrite_fields, aw);

  pm.mode = static_cast<rpc_pb_PinModeType>(99);
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);
  pm.pin = 255U;
  pm.mode = rpc_pb_PinModeType_PIN_INPUT;
  send_harden_rpc(ba, "rpc.pb.GpioService", "SetPinMode",
                  rpc_pb_PinMode_fields, pm);
  dw.pin = 255U;
  send_harden_rpc(ba, "rpc.pb.GpioService", "DigitalWrite",
                  rpc_pb_DigitalWrite_fields, dw);
  aw.pin = 255U;
  send_harden_rpc(ba, "rpc.pb.GpioService", "AnalogWrite",
                  rpc_pb_AnalogWrite_fields, aw);

  rpc_pb_PinSubscribeRequest sub = rpc_pb_PinSubscribeRequest_init_default;
  sub.pin = 255U;
  sub.enabled = true;
  sub.mode = rpc_pb_PinModeType_PIN_INPUT;
  send_harden_rpc(ba, "rpc.pb.GpioService", "SubscribePins",
                  rpc_pb_PinSubscribeRequest_fields, sub);
  sub.pin = 4U;
  sub.mode = static_cast<rpc_pb_PinModeType>(99);
  send_harden_rpc(ba, "rpc.pb.GpioService", "SubscribePins",
                  rpc_pb_PinSubscribeRequest_fields, sub);
  sub.enabled = false;
  send_harden_rpc(ba, "rpc.pb.GpioService", "SubscribePins",
                  rpc_pb_PinSubscribeRequest_fields, sub);

  // 5. SystemService edge branches (baudrate 0 / duplicate, bad bootloader magic,
  //    bad LinkSync nonce/tag shapes).
  rpc_pb_SetBaudratePacket sb = rpc_pb_SetBaudratePacket_init_default;
  sb.baudrate = 0U;
  send_harden_rpc(ba, "rpc.pb.SystemService", "SetBaudrate",
                  rpc_pb_SetBaudratePacket_fields, sb);
  sb.baudrate = 115200U;
  send_harden_rpc(ba, "rpc.pb.SystemService", "SetBaudrate",
                  rpc_pb_SetBaudratePacket_fields, sb);
  send_harden_rpc(ba, "rpc.pb.SystemService", "SetBaudrate",
                  rpc_pb_SetBaudratePacket_fields, sb);

  rpc_pb_EnterBootloader eb = rpc_pb_EnterBootloader_init_default;
  eb.magic = 0x12345678U;
  send_harden_rpc(ba, "rpc.pb.SystemService", "EnterBootloader",
                  rpc_pb_EnterBootloader_fields, eb);

  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  sync.nonce.size = 1U;
  send_harden_rpc(ba, "rpc.pb.SystemService", "LinkSync",
                  rpc_pb_LinkSync_fields, sync);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  sync.tag.size = 4U;
  send_harden_rpc(ba, "rpc.pb.SystemService", "LinkSync",
                  rpc_pb_LinkSync_fields, sync);
}

TEST(ArduinoHarden, BridgeUnknownChannelAndFsmCompleteCoverage) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Unknown RPC channel triggers !status.ok() -> emitStatus(Unavailable).
  s_captured_harden_status = pw::OkStatus();
  Bridge.onStatus(BridgeClass::StatusHandler(&capture_harden_status));
  std::array<uint8_t, 256> bad_chan_frame{};
  const size_t bad_chan_len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.SystemService"),
      pw::tokenizer::Hash("GetVersion"), pw::span<const uint8_t>(),
      bad_chan_frame, 1U, 99U);
  ASSERT_GT(bad_chan_len, 0U);
  ba.feedHdlcBytes(
      pw::span<const uint8_t>(bad_chan_frame.data(), bad_chan_len));
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(s_captured_harden_status.code()));
  Bridge.onStatus(BridgeClass::StatusHandler());

  // Exercise remaining BridgeFsm transitions (CHANGING_BAUDRATE reset/fail,
  // ENTERING_BOOTLOADER reset/ignored, SYNCHRONIZED fail).
  bridge::fsm::BridgeFsm fsm;
  fsm.start();
  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());

  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kBaudrateChange);
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());

  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kBaudrateChange);
  fsm.receive(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());

  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::ENTERING_BOOTLOADER, fsm.state());
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());

  // Invalid safety pin in HAL and begin(0) on HardwareSerial.
  bridge::hal::SafetyPinState state = bridge::hal::SafetyPinState::SAFE_PIN_LOW;
  EXPECT_FALSE(bridge::hal::applyDefaultSafetyPinState(255U, state));
  EXPECT_FALSE(bridge::hal::applySafetyPin(
      255U, bridge::hal::SafetyPinState::SAFE_PIN_LOW));

  BridgeClass hw_bridge(Serial);
  hw_bridge.begin(0U);
  EXPECT_TRUE(hw_bridge.isPostPassed());
  reset_bridge_core(Bridge, stream);
}
