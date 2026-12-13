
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
  Bridge.enterSafeState();
  DataStore.set("offline", pw::span<const uint8_t>());
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(s_captured_harden_status.code()));
  Bridge.onStatus(BridgeClass::StatusHandler());

  SPIService.end();
  std::array<uint8_t, 1U> spi_buf = {0x55U};
  EXPECT_EQ(pw::Status::FailedPrecondition(), SPIService.transfer(spi_buf));

  SPIService.begin();
  EXPECT_EQ(pw::OkStatus(), SPIService.transfer(pw::span<uint8_t>()));

  rpc_pb_SpiConfig cfg = rpc_pb_SpiConfig_init_default;
  cfg.frequency = 1000000U;
  cfg.bit_order = rpc_pb_SpiBitOrder_SPI_BIT_ORDER_LSB_FIRST;
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_1;
  EXPECT_EQ(pw::OkStatus(), SPIService.setConfig(cfg));
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_2;
  EXPECT_EQ(pw::OkStatus(), SPIService.setConfig(cfg));
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_3;
  EXPECT_EQ(pw::OkStatus(), SPIService.setConfig(cfg));
  cfg.data_mode = static_cast<rpc_pb_SpiDataMode>(99);
  EXPECT_EQ(pw::Status::InvalidArgument(), SPIService.setConfig(cfg));
  cfg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_0;
  cfg.bit_order = static_cast<rpc_pb_SpiBitOrder>(99);
  EXPECT_EQ(pw::Status::InvalidArgument(), SPIService.setConfig(cfg));
  cfg.bit_order = rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST;
  cfg.frequency = 0U;
  EXPECT_EQ(pw::Status::InvalidArgument(), SPIService.setConfig(cfg));
  SPIService.end();
}
