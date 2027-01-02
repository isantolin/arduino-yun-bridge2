
#ifndef BRIDGE_ENABLE_TEST_INTERFACE
#define BRIDGE_ENABLE_TEST_INTERFACE
#endif
#include <Arduino.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <string_view>

#include "Bridge.h"
#include "BridgeFaultInjection.h"
#include "BridgeTestInterface.h"
#include "fsm/bridge_fsm.h"
#include "hal/hal_internal.h"
#include "pw_unit_test/framework.h"
#include "services/Console.h"
#include "services/DataStore.h"
#include "services/FileSystem.h"
#include "services/Mailbox.h"
#include "services/Process.h"
#include "services/SPIService.h"
#include "test_support.h"

HardwareSerial Serial;
HardwareSerial Serial1;
Stream* g_arduino_stream_delegate = nullptr;

using bridge::test::TestAccessor;

class BridgeEdgePathsFixture : public testing::Test {
 protected:
  void SetUp() override { bridge::test::fault::reset(); }
};

namespace {

void on_datastore_get(std::string_view, pw::span<const uint8_t>) {}
void on_process_run(int32_t) {}
void on_process_poll(pw::Status, uint16_t, pw::span<const uint8_t>,
                     pw::span<const uint8_t>) {}
uint32_t g_edge_mailbox_calls = 0U;
void on_edge_mailbox_msg(pw::span<const uint8_t>) { ++g_edge_mailbox_calls; }

inline void feed_rpc_request(TestAccessor& ba, uint32_t service_id,
                             uint32_t method_id,
                             pw::span<const uint8_t> payload = {}) {
  send_hdlc_rpc(ba, service_id, method_id, payload);
}

template <typename ProtoMsg>
inline void feed_rpc_request_msg(TestAccessor& ba, uint32_t service_id,
                                 uint32_t method_id, const pb_msgdesc_t* fields,
                                 const ProtoMsg& msg) {
  send_rpc_request<ProtoMsg, 128>(ba, service_id, method_id, fields, msg);
}

template <typename ProtoMsg>
inline void invoke_response(TestAccessor& ba, uint32_t service_id,
                            uint32_t method_id, const pb_msgdesc_t* fields,
                            const ProtoMsg& msg, uint32_t call_id = 0) {
  invoke_rpc_response(ba, service_id, method_id, fields, msg, call_id);
}

TEST_F(BridgeEdgePathsFixture, DispatchValidPayloadHandlersUniqueSeq) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  constexpr uint32_t kFsSvc = pw::tokenizer::Hash("rpc.pb.FileSystemService");
  constexpr uint32_t kProcSvc = pw::tokenizer::Hash("rpc.pb.ProcessService");
  constexpr uint32_t kSpiSvc = pw::tokenizer::Hash("rpc.pb.SpiService");
  constexpr uint32_t kDsSvc = pw::tokenizer::Hash("rpc.pb.DataStoreService");

  // 1. SetBaudrate
  rpc_pb_SetBaudratePacket baud_msg = rpc_pb_SetBaudratePacket_init_default;
  baud_msg.baudrate = 57600;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("SetBaudrate"),
                       rpc_pb_SetBaudratePacket_fields, baud_msg);

  // 2. SetPinMode
  rpc_pb_PinMode pin_mode_msg = rpc_pb_PinMode_init_default;
  pin_mode_msg.pin = 255;
  pin_mode_msg.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, pin_mode_msg);

  // Valid reads exercise both successful Pigweed GPIO/ADC results.
  g_arduino_stub_pin_states[13U].value = HIGH;
  rpc_pb_PinRead pin_read = rpc_pb_PinRead_init_default;
  pin_read.pin = 13U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalRead"),
                       rpc_pb_PinRead_fields, pin_read);
  // Exercise the inactive result as well as the active path above.
  g_arduino_stub_pin_states[13U].value = LOW;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalRead"),
                       rpc_pb_PinRead_fields, pin_read);
  g_arduino_stub_pin_states[13U].value = HIGH;
  pin_read.pin = 0U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("AnalogRead"),
                       rpc_pb_PinRead_fields, pin_read);

  // 3. DigitalWrite
  rpc_pb_DigitalWrite dwrite_msg = rpc_pb_DigitalWrite_init_default;
  dwrite_msg.pin = 255;
  dwrite_msg.value = 1;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalWrite"),
                       rpc_pb_DigitalWrite_fields, dwrite_msg);

  // 4. AnalogWrite
  rpc_pb_AnalogWrite awrite_msg = rpc_pb_AnalogWrite_init_default;
  awrite_msg.pin = 255;
  awrite_msg.value = 42;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("AnalogWrite"),
                       rpc_pb_AnalogWrite_fields, awrite_msg);

  // 5. FileUpload (inbound rejected as UNIMPLEMENTED on MCU server)
  rpc_pb_FileUpload fu_msg = rpc_pb_FileUpload_init_default;
  strncpy(fu_msg.path, "edge.bin", sizeof(fu_msg.path) - 1U);
  fu_msg.size = 4U;
  feed_rpc_request_msg(ba, kFsSvc, pw::tokenizer::Hash("Upload"),
                       rpc_pb_FileUpload_fields, fu_msg);

  // 7. FileRemove
  rpc_pb_FileRemove frm_msg = rpc_pb_FileRemove_init_default;
  strncpy(frm_msg.path, "edge.bin", sizeof(frm_msg.path));
  feed_rpc_request_msg(ba, kFsSvc, pw::tokenizer::Hash("Remove"),
                       rpc_pb_FileRemove_fields, frm_msg);

  // 8. ProcessKill
  rpc_pb_ProcessKill pk_msg = rpc_pb_ProcessKill_init_default;
  pk_msg.pid = 123;
  feed_rpc_request_msg(ba, kProcSvc, pw::tokenizer::Hash("Kill"),
                       rpc_pb_ProcessKill_fields, pk_msg);

  // 9. SpiConfig
  rpc_pb_SpiConfig sc_msg = rpc_pb_SpiConfig_init_default;
  sc_msg.frequency = 1000000;
  sc_msg.bit_order = rpc_pb_SpiBitOrder_SPI_BIT_ORDER_MSB_FIRST;
  sc_msg.data_mode = rpc_pb_SpiDataMode_SPI_DATA_MODE_0;
  feed_rpc_request_msg(ba, kSpiSvc, pw::tokenizer::Hash("SetConfig"),
                       rpc_pb_SpiConfig_fields, sc_msg);

  // 10. SpiBegin & SpiEnd + Mailbox unimplemented server methods
  constexpr uint32_t kMailboxSvc = pw::tokenizer::Hash("rpc.pb.MailboxService");
  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("Begin"));
  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("End"));
  feed_rpc_request(ba, kMailboxSvc, pw::tokenizer::Hash("Read"));
  feed_rpc_request(ba, kMailboxSvc, pw::tokenizer::Hash("Available"));
  feed_rpc_request(ba, kMailboxSvc, pw::tokenizer::Hash("Processed"));

  // 11. GetCapabilities
  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("GetCapabilities"));

  // 12. SpiTransfer
  rpc_pb_SpiTransfer st_msg = rpc_pb_SpiTransfer_init_default;
  feed_rpc_request_msg(ba, kSpiSvc, pw::tokenizer::Hash("Transfer"),
                       rpc_pb_SpiTransfer_fields, st_msg);

  // 13. DataStoreGet response
  DataStore.get("edge_key", DataStoreType::GetHandler(on_datastore_get));
  rpc_pb_DatastoreGetResponse ds_resp =
      rpc_pb_DatastoreGetResponse_init_default;
  ds_resp.value.size = 4;
  ds_resp.value.bytes[0] = 1;
  ds_resp.value.bytes[1] = 2;
  ds_resp.value.bytes[2] = 3;
  ds_resp.value.bytes[3] = 4;
  invoke_response(ba, kDsSvc, pw::tokenizer::Hash("Get"),
                  rpc_pb_DatastoreGetResponse_fields, ds_resp);

  // 15. ProcessRunAsync response
  Process.runAsync("ls", pw::span<const std::string_view>(),
                   ProcessType::ProcessRunHandler(on_process_run));
  rpc_pb_ProcessRunAsyncResponse pr_resp =
      rpc_pb_ProcessRunAsyncResponse_init_default;
  pr_resp.pid = 123;
  invoke_response(ba, kProcSvc, pw::tokenizer::Hash("RunAsync"),
                  rpc_pb_ProcessRunAsyncResponse_fields, pr_resp);

  // 16. ProcessPoll response
  Process.poll(123, ProcessType::ProcessPollHandler(on_process_poll));
  rpc_pb_ProcessPollResponse pp_resp = rpc_pb_ProcessPollResponse_init_default;
  pp_resp.status = 0;
  pp_resp.exit_code = 0;
  pp_resp.stdout_data.size = 4;
  pp_resp.stderr_data.size = 4;
  invoke_response(ba, kProcSvc, pw::tokenizer::Hash("Poll"),
                  rpc_pb_ProcessPollResponse_fields, pp_resp);

  Bridge.process();
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, DispatchMalformedPayloadPaths) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  constexpr uint32_t kFsSvc = pw::tokenizer::Hash("rpc.pb.FileSystemService");
  constexpr uint32_t kProcSvc = pw::tokenizer::Hash("rpc.pb.ProcessService");
  constexpr uint32_t kSpiSvc = pw::tokenizer::Hash("rpc.pb.SpiService");
  constexpr uint32_t kClkSvc = pw::tokenizer::Hash("rpc.pb.ClockSyncService");
  constexpr uint32_t kDsSvc = pw::tokenizer::Hash("rpc.pb.DataStoreService");
  constexpr uint32_t kMailboxSvc = pw::tokenizer::Hash("rpc.pb.MailboxService");

  // Malformed payload: truncated or invalid wire bytes
  const uint8_t malformed_bytes[] = {0xC1, 0xFF, 0xEE, 0xDD};
  pw::span<const uint8_t> bad_pl(malformed_bytes, sizeof(malformed_bytes));

  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("SetBaudrate"), bad_pl);
  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("EnterBootloader"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("DigitalWrite"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("AnalogWrite"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("DigitalRead"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("AnalogRead"), bad_pl);
  feed_rpc_request(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"), bad_pl);
  feed_rpc_request(ba, kFsSvc, pw::tokenizer::Hash("Upload"), bad_pl);
  feed_rpc_request(ba, kFsSvc, pw::tokenizer::Hash("Remove"), bad_pl);
  feed_rpc_request(ba, kProcSvc, pw::tokenizer::Hash("Kill"), bad_pl);
  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("SetConfig"), bad_pl);
  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("Transfer"), bad_pl);
  feed_rpc_request(ba, kClkSvc, pw::tokenizer::Hash("ClockSync"), bad_pl);

  // Malformed responses
  DataStore.get("edge_key", DataStoreType::GetHandler(on_datastore_get));
  Process.runAsync("ls", pw::span<const std::string_view>(),
                   ProcessType::ProcessRunHandler(on_process_run));
  Process.poll(123, ProcessType::ProcessPollHandler(on_process_poll));
  pw::rpc::internal::Packet bad_pkt(
      pw::rpc::internal::pwpb::PacketType::RESPONSE, 1, kDsSvc,
      pw::tokenizer::Hash("Get"), 0,
      pw::as_bytes(pw::span(bad_pl.data(), bad_pl.size())));
  ba.invokeRpcResponse(bad_pkt);

  bad_pkt.set_service_id(kMailboxSvc);
  bad_pkt.set_method_id(pw::tokenizer::Hash("Read"));
  ba.invokeRpcResponse(bad_pkt);

  bad_pkt.set_service_id(kMailboxSvc);
  bad_pkt.set_method_id(pw::tokenizer::Hash("Available"));
  ba.invokeRpcResponse(bad_pkt);

  bad_pkt.set_service_id(kFsSvc);
  bad_pkt.set_method_id(pw::tokenizer::Hash("Read"));
  bad_pkt.set_type(pw::rpc::internal::pwpb::PacketType::SERVER_STREAM);
  ba.invokeRpcResponse(bad_pkt);
  bad_pkt.set_type(pw::rpc::internal::pwpb::PacketType::RESPONSE);

  bad_pkt.set_service_id(kProcSvc);
  bad_pkt.set_method_id(pw::tokenizer::Hash("RunAsync"));
  ba.invokeRpcResponse(bad_pkt);

  bad_pkt.set_service_id(kProcSvc);
  bad_pkt.set_method_id(pw::tokenizer::Hash("Poll"));
  ba.invokeRpcResponse(bad_pkt);

  Bridge.process();
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, PacketReceivedSecurityPaths) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");

  // 1. Valid HDLC frame with DigitalWrite succeeds
  rpc_pb_DigitalWrite dw = rpc_pb_DigitalWrite_init_default;
  dw.pin = 13;
  dw.value = 1;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalWrite"),
                       rpc_pb_DigitalWrite_fields, dw);
  EXPECT_TRUE(Bridge.isSynchronized());
  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[13U].mode);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[13U].value);

  // 2. Corrupt FCS frame is dropped by decoder
  std::array<uint8_t, 128> corrupt_frame;
  size_t len =
      build_hdlc_rpc_frame(1, pw::rpc::internal::pwpb::PacketType::REQUEST,
                           kGpioSvc, pw::tokenizer::Hash("DigitalWrite"),
                           pw::span<const uint8_t>(), corrupt_frame);
  EXPECT_GT(len, 2);
  if (len >= 2) {
    corrupt_frame[len - 2] ^= 0xFF;  // Corrupt CRC
  }
  ba.feedHdlcBytes(pw::span<const uint8_t>(corrupt_frame.data(), len));
  EXPECT_TRUE(Bridge.isSynchronized());

  // 3. Truncated RPC packet inside HDLC frame (< 4 bytes)
  const uint8_t short_bytes[] = {0x01, 0x02};
  std::array<uint8_t, 64> hdlc_short;
  size_t short_len = TestHdlc::encodeUIFrame(
      1, pw::span<const uint8_t>(short_bytes, sizeof(short_bytes)), hdlc_short);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_short.data(), short_len));
  EXPECT_TRUE(Bridge.isSynchronized());

  // 4. Unknown HDLC address (e.g. 0x99) dropped safely
  std::array<uint8_t, 64> hdlc_unknown_addr;
  size_t unk_len = TestHdlc::encodeUIFrame(
      0x99, pw::span<const uint8_t>(short_bytes, sizeof(short_bytes)),
      hdlc_unknown_addr);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_unknown_addr.data(), unk_len));
  EXPECT_TRUE(Bridge.isSynchronized());

  // 5. Unsynchronized access with shared secret set rejects non-LinkSync RPC
  resetArduinoStubPinStates();
  reset_bridge_core(Bridge, stream, 0U, "top-secret");
  auto& secret_bridge = TestAccessor::create(Bridge);
  secret_bridge.clearSynchronized();

  dw.pin = 14;
  dw.value = 1;
  feed_rpc_request_msg(secret_bridge, kGpioSvc,
                       pw::tokenizer::Hash("DigitalWrite"),
                       rpc_pb_DigitalWrite_fields, dw);
  EXPECT_FALSE(secret_bridge.isSynchronized());
  EXPECT_NE(HIGH, g_arduino_stub_pin_states[14U].value);
}

// The Frame API deliberately exposes const data. The Bridge owns the
// decoder's mutable storage and can safely recover a mutable view of this
// frame's payload without copying it or casting away const.
TEST_F(BridgeEdgePathsFixture, HdlcTransmitPathGuardsAndEncodesFrames) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  const std::array<uint8_t, 3> payload = {0x11U, 0x22U, 0x33U};
  const auto payload_view =
      pw::span<const uint8_t>(payload.data(), payload.size());

  // An unauthenticated session writes an ordinary upstream HDLC frame.
  EXPECT_TRUE(ba.invokeWriteHdlcFrame(1U, payload_view));
  EXPECT_GT(stream.tx_buf.len, 0U);

  // Explicit plaintext responses bypass AEAD even with a shared secret.
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& authenticated = TestAccessor::create(Bridge);
  EXPECT_TRUE(authenticated.invokeWriteHdlcFrame(1U, payload_view, true));

  // The authenticated route fails closed until session keys are available.
  EXPECT_FALSE(authenticated.invokeWriteHdlcFrame(1U, payload_view));
  authenticated.setSessionKeysReady(true);
  EXPECT_TRUE(authenticated.invokeWriteHdlcFrame(1U, payload_view));

  // Invalid address and exhausted nonce counter are rejected before output.
  EXPECT_FALSE(authenticated.invokeWriteHdlcFrame(256U, payload_view));
  authenticated.setTxAeadCounter(UINT64_MAX);
  EXPECT_FALSE(authenticated.invokeWriteHdlcFrame(1U, payload_view));

  // A missing transport is rejected before choosing either plaintext or AEAD.
  authenticated.setNullStream();
  EXPECT_FALSE(authenticated.invokeWriteHdlcFrame(1U, payload_view, true));
}

TEST_F(BridgeEdgePathsFixture,
       AeadRpcChannelOutputCoversPlainAndEncryptedSends) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& plain = TestAccessor::create(Bridge);
  const std::array<uint8_t, 3> packet = {0xA1U, 0xB2U, 0xC3U};
  const auto packet_view =
      pw::span<const uint8_t>(packet.data(), packet.size());
  EXPECT_TRUE(plain.invokeChannelSend(pw::as_bytes(packet_view)).ok());
  EXPECT_GT(stream.tx_buf.len, 0U);

  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& authenticated = TestAccessor::create(Bridge);
  authenticated.setSessionKeysReady(true);
  stream.tx_buf.clear();
  EXPECT_TRUE(authenticated.invokeChannelSend(pw::as_bytes(packet_view)).ok());
  EXPECT_GT(stream.tx_buf.len, 0U);
}

TEST_F(BridgeEdgePathsFixture, SerialTaskConsumesDecodedUartInput) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  const std::array<uint8_t, 2> payload = {0x11U, 0x22U};
  std::array<uint8_t, 64> frame = {};
  const size_t length = TestHdlc::encodeUIFrame(
      0x99U, pw::span<const uint8_t>(payload.data(), payload.size()), frame);
  ASSERT_GT(length, 0U);
  stream.feed(frame.data(), length);
  EXPECT_EQ(length, static_cast<size_t>(stream.available()));

  ba.invokeSerialTask();
  EXPECT_EQ(0, stream.available());
}

TEST_F(BridgeEdgePathsFixture, FsmStartupHandshakeAndBaudrateTransitions) {
  bridge::fsm::BridgeFsm fsm;

  // Events received before start are ignored.
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());

  fsm.start();
  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());

  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::HANDSHAKE, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());
  fsm.receive(bridge::fsm::Event::kReset);
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  EXPECT_EQ(bridge::fsm::StateId::SYNCHRONIZED, fsm.state());

  fsm.receive(bridge::fsm::Event::kBaudrateChange);
  EXPECT_EQ(bridge::fsm::StateId::CHANGING_BAUDRATE, fsm.state());
  fsm.receive(bridge::fsm::Event::kBaudrateApplied);
  EXPECT_EQ(bridge::fsm::StateId::SYNCHRONIZED, fsm.state());

  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(bridge::fsm::StateId::ENTERING_BOOTLOADER, fsm.state());
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());
}

TEST_F(BridgeEdgePathsFixture, MutableHdlcFrameViewAliasesDecoderStorage) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  const std::array<uint8_t, 3> payload = {0x11U, 0x22U, 0x33U};
  pw::stream::MemoryWriterBuffer<64> encoded_frame;
  ASSERT_TRUE(pw::hdlc::WriteUIFrame(rpc::RPC_HDLC_ADDRESS_RPC,
                                     pw::as_bytes(pw::span<const uint8_t>(
                                         payload.data(), payload.size())),
                                     encoded_frame)
                  .ok());

  const auto* encoded = reinterpret_cast<const uint8_t*>(encoded_frame.data());
  pw::Result<pw::hdlc::Frame> decoded = pw::Status::Unavailable();
  for (size_t i = 0; i < encoded_frame.bytes_written(); ++i) {
    decoded = ba.processHdlcByte(encoded[i]);
  }
  ASSERT_TRUE(decoded.ok());

  const pw::ConstByteSpan frame_data = decoded.value().data();
  const pw::ByteSpan mutable_data = ba.mutableHdlcFrameData(decoded.value());
  ASSERT_EQ(frame_data.size(), mutable_data.size());
  ASSERT_EQ(reinterpret_cast<uintptr_t>(frame_data.data()),
            reinterpret_cast<uintptr_t>(mutable_data.data()));
  ASSERT_EQ(payload.size(), mutable_data.size());

  const auto replacement = static_cast<pw::ByteSpan::element_type>(0x5AU);
  mutable_data[0] = replacement;
  EXPECT_EQ(replacement, decoded.value().data()[0]);
}

TEST_F(BridgeEdgePathsFixture, ConsoleAndPolicyEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  Console.begin();

  Bridge.enterSafeState();
  EXPECT_EQ(-1, Console.peek());
  EXPECT_EQ(-1, Console.read());

  std::array<char, bridge::config::CONSOLE_TX_BUFFER_SIZE> fill_chars{};
  std::fill(fill_chars.begin(), fill_chars.end(), 'x');
  std::for_each(fill_chars.begin(), fill_chars.end(),
                [](char c) { Console.write(c); });
  EXPECT_EQ(0, static_cast<uint32_t>(Console.write('z')));

  // Feed console raw bytes on HDLC Address 0x03
  reset_bridge_core(Bridge, stream);
  auto& ba2 = TestAccessor::create(Bridge);
  ba2.setSynchronized();
  Console.begin();

  const uint8_t console_in[] = {0x41, 0x42};
  std::array<uint8_t, 64> hdlc_console;
  size_t len = TestHdlc::encodeUIFrame(
      3, pw::span<const uint8_t>(console_in, sizeof(console_in)), hdlc_console);
  ba2.feedHdlcBytes(pw::span<const uint8_t>(hdlc_console.data(), len));

  EXPECT_EQ(0x41, Console.peek());
  EXPECT_EQ(0x41, Console.read());
  EXPECT_EQ(0x42, Console.read());
  EXPECT_EQ(-1, Console.read());

  // Send console/log stream with null stream returns false
  ba2.setNullStream();
  EXPECT_FALSE(Bridge.sendConsoleStream(
      pw::span<const uint8_t>(console_in, sizeof(console_in))));
  EXPECT_FALSE(Bridge.sendLogStream(
      pw::span<const uint8_t>(console_in, sizeof(console_in))));

  Bridge.enterSafeState();
  EXPECT_FALSE(Bridge.sendLogStream(
      pw::span<const uint8_t>(console_in, sizeof(console_in))));
}

TEST_F(BridgeEdgePathsFixture, ObserverAndTaskRuntimeEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  ba.invokeSerialTask();
  ba.invokeTimerTask();

  class FlowStream : public Stream {
   public:
    int avail = 0;
    int available() override { return avail; }
    int read() override { return -1; }
    int peek() override { return -1; }
    size_t write(uint8_t) override { return 1; }
    size_t write(const uint8_t*, size_t s) override { return s; }
    void flush() override {}
  } flow;
  reset_bridge_core(Bridge, flow);
  auto& ba_flow = TestAccessor::create(Bridge);
  flow.avail = bridge::config::FLOW_CONTROL_XOFF_THRESHOLD + 1;
  ba_flow.invokeSerialTask();
  EXPECT_TRUE(ba_flow.isSerialXoffSent());

  // Keep XOFF latched while the receive queue remains above the XON threshold.
  // This exercises the short-circuit false branch of the XON recovery check.
  ba_flow.invokeSerialTask();
  EXPECT_TRUE(ba_flow.isSerialXoffSent());

  flow.avail = bridge::config::FLOW_CONTROL_XON_THRESHOLD - 1;
  ba_flow.invokeSerialTask();
  EXPECT_FALSE(ba_flow.isSerialXoffSent());
  ba_flow.setSynchronized();
  ba_flow.invokeSendFlowControl(true);
  ba_flow.invokeSendFlowControl(false);
  ba_flow.setTxEnabled(false);
  ba_flow.invokeSendFlowControl(true);
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, TimerLinkAndBootloaderEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0, nullptr);
  auto& ba = TestAccessor::create(Bridge);
  ba.invokeTimerTask();

  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");

  // LinkSync
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x11, 12);
  sync.nonce.size = 12;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);

  // LinkReset
  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));
  EXPECT_FALSE(Bridge.isSynchronized());

  // SetBaudrate
  rpc_pb_SetBaudratePacket baud_msg = rpc_pb_SetBaudratePacket_init_default;
  baud_msg.baudrate = 115200;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("SetBaudrate"),
                       rpc_pb_SetBaudratePacket_fields, baud_msg);

  // EnterBootloader
  rpc_pb_EnterBootloader boot_msg = rpc_pb_EnterBootloader_init_default;
  boot_msg.magic = rpc::RPC_BOOTLOADER_MAGIC;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("EnterBootloader"),
                       rpc_pb_EnterBootloader_fields, boot_msg);
}

TEST_F(BridgeEdgePathsFixture, ServiceCapacityAndSendFailEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  rpc_pb_PinMode pm = rpc_pb_PinMode_init_default;
  pm.pin = 13;
  pm.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, pm);

  Console.begin();
  Console.process();

  Bridge.enterSafeState();
  DataStore.get("key", DataStoreType::GetHandler(on_datastore_get));
  Process.poll(123, ProcessType::ProcessPollHandler(on_process_poll));
  EXPECT_FALSE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, FilesystemSpiFsmEdges) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kSpiSvc = pw::tokenizer::Hash("rpc.pb.SpiService");

  rpc_pb_FileRemove frp = rpc_pb_FileRemove_init_default;
  strncpy(frp.path, "/bad", sizeof(frp.path) - 1U);
  FileSystem._onRemove(frp);

  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("Begin"));

  std::array<uint8_t, 3> spi_payload = {0xA1, 0xB2, 0xC3};
  rpc_pb_SpiTransfer stp = rpc_pb_SpiTransfer_init_default;
  stp.data.size = spi_payload.size();
  std::copy_n(spi_payload.data(), spi_payload.size(), stp.data.bytes);
  feed_rpc_request_msg(ba, kSpiSvc, pw::tokenizer::Hash("Transfer"),
                       rpc_pb_SpiTransfer_fields, stp);

  feed_rpc_request(ba, kSpiSvc, pw::tokenizer::Hash("End"));

  bridge::fsm::BridgeFsm fsm;
  fsm.start();
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, LinkSyncAuthenticationPaths) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);

  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");

  // A correctly authenticated LinkSync succeeds with a 16-byte nonce.
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0xAB, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSynchronized());

  // If the host-side MCU nonce provider fails, the authenticated handshake
  // fails closed and no session key is left active.
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& nonce_failure = TestAccessor::create(Bridge);
  rpc_pb_LinkSync nonce_failure_sync = rpc_pb_LinkSync_init_default;
  memset(nonce_failure_sync.nonce.bytes, 0xCD, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  nonce_failure_sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  nonce_failure.computeHandshakeTag(nonce_failure_sync.nonce.bytes,
                                    nonce_failure_sync.nonce.size,
                                    nonce_failure_sync.tag.bytes);
  nonce_failure_sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_NONCE_READ_FAIL);
  feed_rpc_request_msg(nonce_failure, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, nonce_failure_sync);
  EXPECT_FALSE(nonce_failure.isSynchronized());
  EXPECT_FALSE(nonce_failure.isSessionKeysReady());

  // An empty tag is never accepted when a shared secret is configured.
  ba.clearSynchronized();
  sync.tag.size = 0;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_FALSE(ba.isSynchronized());

  // A non-empty tag is never accepted when no shared secret is configured.
  reset_bridge_core(Bridge, stream, 0U, "");
  sync.tag.size = 1;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_FALSE(ba.isSynchronized());

  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));

  // The explicitly unauthenticated mode requires an empty tag and a valid
  // nonce.
  sync.tag.size = 0;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSynchronized());

  // A short nonce is rejected even when authentication is disabled.
  ba.clearSynchronized();
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH - 1U;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_FALSE(ba.isSynchronized());

  // The firmware self-tests cover SHA-256, HMAC-SHA256, and ChaCha20-Poly1305.
  EXPECT_TRUE(rpc::security::run_cryptographic_self_tests());
}

TEST_F(BridgeEdgePathsFixture, FaultInjectionHarnessPaths) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  bridge::test::fault::set_clock_ms(0U);
  SPIService.begin();
  std::array<uint8_t, 2> spi_buf = {0x10, 0x20};
  bridge::test::fault::enable(bridge::test::fault::FaultPoint::SPI_TIMEOUT);
  EXPECT_TRUE(SPIService.transfer(pw::span<uint8_t>(spi_buf)) ==
              pw::Status::DeadlineExceeded());
  SPIService.end();

  EXPECT_TRUE(rpc::security::run_cryptographic_self_tests());

  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_FORCE_POST_FAIL);
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, "top-secret");

  bridge::test::fault::reset();
  reset_bridge_core(Bridge, stream);
  auto& ba2 = TestAccessor::create(Bridge);
  ba2.setSynchronized();

  ba2.setHardwareSerial(&Serial);
  ba2.setPendingBaudrate(115200U);
  ba2.onBaudrateChange();

  class FlowStream : public Stream {
   public:
    int avail = 0;
    int available() override { return avail; }
    int read() override { return -1; }
    int peek() override { return -1; }
    size_t write(uint8_t) override { return 1; }
    size_t write(const uint8_t*, size_t s) override { return s; }
    void flush() override {}
  } flow;
  reset_bridge_core(Bridge, flow);
  auto& ba_flow = TestAccessor::create(Bridge);
  ba_flow.setSerialTaskXoffSent(true);
  flow.avail = bridge::config::FLOW_CONTROL_XON_THRESHOLD - 1;
  ba_flow.invokeSerialTask();
}

TEST_F(BridgeEdgePathsFixture,
       PowerOnSelfTestsFailClosedForStackAndSramFaults) {
  // A failed stack-boundary check prevents the SRAM probe from running.
  bridge::test::fault::reset();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_STACK_BOUNDARY_FAIL);
  EXPECT_FALSE(bridge::hal::internal::run_power_on_self_tests_impl());

  // A valid canary and boundary are insufficient when free stack margin is
  // below the required threshold.
  bridge::test::fault::reset();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_LOW_MEMORY);
  EXPECT_FALSE(bridge::hal::internal::run_power_on_self_tests_impl());

  // Exercise both the primary and complementary SRAM read-back mismatch paths.
  bridge::test::fault::reset();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_SRAM_PROBE_FAIL);
  EXPECT_FALSE(bridge::hal::internal::run_power_on_self_tests_impl());

  bridge::test::fault::reset();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_SRAM_COMPLEMENT_FAIL);
  EXPECT_FALSE(bridge::hal::internal::run_power_on_self_tests_impl());

  bridge::test::fault::reset();
  EXPECT_TRUE(bridge::hal::internal::run_power_on_self_tests_impl());
}

TEST_F(BridgeEdgePathsFixture, ArchitecturalExtensionsEdgePaths) {
  rpc_pb_Capabilities caps = rpc_pb_Capabilities_init_default;
  bridge::hal::fillCapabilities(caps);
  EXPECT_EQ(rpc::PROTOCOL_VERSION, caps.ver);
  EXPECT_TRUE(caps.board_name[0] != '\0');

  // Exercise applySafetyPin all states and default
  EXPECT_TRUE(bridge::hal::applySafetyPin(
      10, bridge::hal::SafetyPinState::SAFE_PIN_LOW));
  EXPECT_TRUE(bridge::hal::applySafetyPin(
      10, bridge::hal::SafetyPinState::SAFE_PIN_HIGH));
  EXPECT_TRUE(bridge::hal::applySafetyPin(
      10, bridge::hal::SafetyPinState::SAFE_PIN_INPUT_PULLUP));
  EXPECT_TRUE(bridge::hal::applySafetyPin(
      10, bridge::hal::SafetyPinState::SAFE_PIN_INPUT));
  EXPECT_FALSE(bridge::hal::applySafetyPin(
      10, static_cast<bridge::hal::SafetyPinState>(99)));

  // Safety pins registration and overflow
  Bridge.clearSafetyPins();
  std::array<uint8_t, 10> pin_range{};
  uint8_t current_pin = 1;
  std::generate(pin_range.begin(), pin_range.end(),
                [&current_pin]() { return current_pin++; });
  std::for_each(pin_range.begin(), pin_range.end(), [](uint8_t p) {
    Bridge.registerSafetyPin(p, BridgeClass::SafetyPinState::SAFE_PIN_LOW);
  });
  Bridge.registerSafetyPin(1, BridgeClass::SafetyPinState::SAFE_PIN_HIGH);
  Bridge.enterSafeState();
  Bridge.clearSafetyPins();

  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Watchdog timeout branches
  Bridge.setWatchdogTimeout(100);
  EXPECT_EQ(100, Bridge.getWatchdogTimeout());
  const uint32_t watchdog_now = bridge::hal::nowMillis();
  ba.setLastRxMs(watchdog_now);
  ba.invokeWatchdog();  // (now - last_rx_ms) <= 100 -> does NOT expire
  ba.setLastRxMs(watchdog_now - 200U);
  ba.invokeWatchdog();  // (now - last_rx_ms) > 100 -> EXPIRES
  Bridge.setWatchdogTimeout(0);
  EXPECT_EQ(0, Bridge.getWatchdogTimeout());

  ba.clearSynchronized();
  Bridge.setWatchdogTimeout(100);
  ba.invokeWatchdog();
  EXPECT_FALSE(Bridge.isSynchronized());

  Bridge.setWatchdogTimeout(0);
  ba.setSynchronized();
  ba.invokeWatchdog();
  EXPECT_TRUE(Bridge.isSynchronized());

  constexpr uint32_t kClkSvc = pw::tokenizer::Hash("rpc.pb.ClockSyncService");
  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");

  // ClockSync
  rpc_pb_ClockSyncRequest sync_req = rpc_pb_ClockSyncRequest_init_default;
  sync_req.host_time_us = 987654321ULL;
  feed_rpc_request_msg(ba, kClkSvc, pw::tokenizer::Hash("ClockSync"),
                       rpc_pb_ClockSyncRequest_fields, sync_req);

  // Disable non-existent pin
  rpc_pb_PinSubscribeRequest sub_dis_unreg =
      rpc_pb_PinSubscribeRequest_init_default;
  sub_dis_unreg.pin = 99;
  sub_dis_unreg.enabled = false;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_dis_unreg);

  // Subscribe pin INPUT
  rpc_pb_PinSubscribeRequest sub_req = rpc_pb_PinSubscribeRequest_init_default;
  sub_req.pin = 2;
  sub_req.mode = rpc_pb_PinModeType_PIN_INPUT;
  sub_req.interval_ms = 10;
  sub_req.hysteresis = 1;
  sub_req.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_req);

  // Subscribe pin INPUT_PULLUP
  rpc_pb_PinSubscribeRequest sub_pu = rpc_pb_PinSubscribeRequest_init_default;
  sub_pu.pin = 3;
  sub_pu.mode = rpc_pb_PinModeType_PIN_INPUT_PULLUP;
  sub_pu.interval_ms = 10;
  sub_pu.hysteresis = 2;
  sub_pu.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_pu);

  // Subscribe pin OUTPUT
  rpc_pb_PinSubscribeRequest sub_an = rpc_pb_PinSubscribeRequest_init_default;
  sub_an.pin = 4;
  sub_an.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  sub_an.interval_ms = 10;
  sub_an.hysteresis = 5;
  sub_an.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_an);

  // Update existing subscription
  sub_req.interval_ms = 5;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_req);

  // Fill subscriptions to full capacity (8 max) then attempt 9th
  std::array<uint8_t, 8> sub_pins{};
  uint8_t sub_pin_val = 10;
  std::generate(sub_pins.begin(), sub_pins.end(),
                [&sub_pin_val]() { return sub_pin_val++; });
  std::for_each(sub_pins.begin(), sub_pins.end(), [&ba, kGpioSvc](uint8_t p) {
    rpc_pb_PinSubscribeRequest s = rpc_pb_PinSubscribeRequest_init_default;
    s.pin = p;
    s.enabled = true;
    feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                         rpc_pb_PinSubscribeRequest_fields, s);
  });
  rpc_pb_PinSubscribeRequest sub_overflow =
      rpc_pb_PinSubscribeRequest_init_default;
  sub_overflow.pin = 50;
  sub_overflow.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_overflow);
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_req);

  // Subscription task execution paths (advance clock past zero so initial
  // reports record a non-zero last_report_ms and subsequent hysteresis checks
  // actually evaluate diff < hysteresis).
  bridge::test::fault::advance_clock_ms(100U);
  ba.clearSynchronized();
  ba.invokeSubscriptionTask();  // !isSynchronized()
  ba.setSynchronized();

  ba.setSubscriptionLastReportMs(0, bridge::hal::nowMillis());
  ba.invokeSubscriptionTask();  // now - last_report_ms < interval_ms

  ba.setSubscriptionLastReportMs(0, bridge::hal::nowMillis() - 50U);
  ba.setSubscriptionLastValue(0, 100);
  ba.invokeSubscriptionTask();  // diff >= hysteresis -> updates last_report_ms

  bridge::test::fault::advance_clock_ms(50U);
  ba.setSubscriptionLastValue(0, 0);
  ba.invokeSubscriptionTask();  // diff < hysteresis with non-zero
                                // last_report_ms

  ba.setSubscriptionActive(0, false);  // Erase the subscription.
  ba.invokeSubscriptionTask();         // No active vector entry remains.

  // Disable subscription
  sub_req.enabled = false;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub_req);

  // A live synchronized link without an active server-stream writer must
  // reject unsolicited pin events.
  reset_bridge_core(Bridge, stream);
  auto& ba_no_writer = TestAccessor::create(Bridge);
  ba_no_writer.setSynchronized();
  EXPECT_FALSE(Bridge.sendPinEvent(13, 1));

  // Exercise begin() with baudrate zero: initialization must not restart UART.
  Bridge.begin(0, nullptr);

  // Pin read out of bounds
  rpc_pb_PinRead bad_read = rpc_pb_PinRead_init_default;
  bad_read.pin = 250;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalRead"),
                       rpc_pb_PinRead_fields, bad_read);
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("AnalogRead"),
                       rpc_pb_PinRead_fields, bad_read);

  // Null stream paths
  ba.setNullStream();
  ba.invokeInitializeRuntime();
  EXPECT_FALSE(Bridge.sendPinEvent(13, 1));
  reset_bridge_core(Bridge, stream);
  ba.setSynchronized();
}

TEST_F(BridgeEdgePathsFixture, HostOutputCapabilityFaultsFailClosed) {
  // Simulate a board where a numerically valid GPIO cannot be driven as an
  // output. The host HAL must fall back to input-pullup instead of asserting
  // output mode or leaving the pin in an unknown state.
  resetArduinoStubPinStates();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_OUTPUT_PIN_UNAVAILABLE);
  bridge::hal::forceSafeState();
  EXPECT_EQ(INPUT_PULLUP, g_arduino_stub_pin_states[2U].mode);
  EXPECT_TRUE(bridge::hal::isValidDigitalOutputPin(2U));

  // The per-pin safety API must fail closed when an output capability check
  // fails; it must not configure the pin or write an output level.
  bridge::test::fault::reset();
  resetArduinoStubPinStates();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_OUTPUT_PIN_UNAVAILABLE);
  EXPECT_FALSE(bridge::hal::applySafetyPin(
      9U, bridge::hal::SafetyPinState::SAFE_PIN_HIGH));
  EXPECT_EQ(0xFF, g_arduino_stub_pin_states[9U].mode);
  EXPECT_EQ(0xFF, g_arduino_stub_pin_states[9U].value);

  // Safety-pin registration accepts a byte-sized identifier, but entering
  // safe state must ignore a pin outside the detected board's digital range.
  bridge::test::fault::reset();
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  Bridge.clearSafetyPins();
  Bridge.registerSafetyPin(bridge::hal::digitalPinCount(),
                           BridgeClass::SafetyPinState::SAFE_PIN_LOW);
  Bridge.enterSafeState();
  EXPECT_FALSE(Bridge.isSynchronized());
  Bridge.clearSafetyPins();
}

TEST_F(BridgeEdgePathsFixture, CounterNonceUsesSharedBoundedEncoding) {
  constexpr std::array<uint8_t, 10> kSecret = {
      0x10U, 0x21U, 0x32U, 0x43U, 0x54U,
      0x65U, 0x76U, 0x87U, 0x98U, 0xA9U};
  const pw::span<const uint8_t> secret(kSecret.data(), kSecret.size());
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> first_nonce{};
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> second_nonce{};
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH - 1U> short_nonce{};
  uint64_t handshake_counter = 0U;

  EXPECT_TRUE(bridge::hal::internal::fillCounterNonce(
      secret, 7U, handshake_counter,
      pw::span<uint8_t>(first_nonce.data(), first_nonce.size())));
  EXPECT_EQ(handshake_counter, 1U);
  EXPECT_TRUE(bridge::hal::internal::fillCounterNonce(
      secret, 7U, handshake_counter,
      pw::span<uint8_t>(second_nonce.data(), second_nonce.size())));
  EXPECT_EQ(handshake_counter, 2U);
  EXPECT_NE(first_nonce, second_nonce);

  EXPECT_FALSE(bridge::hal::internal::fillCounterNonce(
      secret, 7U, handshake_counter,
      pw::span<uint8_t>(short_nonce.data(), short_nonce.size())));
  EXPECT_EQ(handshake_counter, 2U);
}

TEST_F(BridgeEdgePathsFixture, AwaitSynchronizationSuccessAndTimeout) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& synchronized = TestAccessor::create(Bridge);
  synchronized.setSynchronized();
  EXPECT_TRUE(Bridge.awaitSynchronization(0U, 0U));
  EXPECT_TRUE(Bridge.isSynchronized());

  reset_bridge_core(Bridge, stream);
  EXPECT_FALSE(Bridge.awaitSynchronization(0U, 0U));
  EXPECT_FALSE(Bridge.isSynchronized());
}

TEST_F(BridgeEdgePathsFixture, ForceSafeStateUsesCoreBusPinMap) {
  resetArduinoStubPinStates();
  bridge::hal::forceSafeState();

  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[PIN_SPI_SS].mode);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[PIN_SPI_SS].value);
  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[PIN_SPI_SCK].mode);
  EXPECT_EQ(LOW, g_arduino_stub_pin_states[PIN_SPI_SCK].value);
  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[PIN_SPI_MOSI].mode);
  EXPECT_EQ(LOW, g_arduino_stub_pin_states[PIN_SPI_MOSI].value);
  EXPECT_EQ(INPUT, g_arduino_stub_pin_states[PIN_SPI_MISO].mode);
  EXPECT_EQ(INPUT_PULLUP, g_arduino_stub_pin_states[PIN_WIRE_SDA].mode);
  EXPECT_EQ(INPUT_PULLUP, g_arduino_stub_pin_states[PIN_WIRE_SCL].mode);

  EXPECT_EQ(0xFF, g_arduino_stub_pin_states[0].mode);
  EXPECT_EQ(0xFF, g_arduino_stub_pin_states[1].mode);
}

TEST_F(BridgeEdgePathsFixture, DefaultSafePinResolverAppliesResolvedState) {
  using bridge::hal::SafetyPinState;

  resetArduinoStubPinStates();
  SafetyPinState state = SafetyPinState::SAFE_PIN_INPUT;
  EXPECT_FALSE(bridge::hal::applyDefaultSafetyPinState(0U, state));
  EXPECT_FALSE(bridge::hal::applyDefaultSafetyPinState(1U, state));

  ASSERT_TRUE(bridge::hal::applyDefaultSafetyPinState(PIN_SPI_SS, state));
  EXPECT_EQ(SafetyPinState::SAFE_PIN_HIGH, state);
  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[PIN_SPI_SS].mode);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[PIN_SPI_SS].value);

  ASSERT_TRUE(bridge::hal::applyDefaultSafetyPinState(PIN_SPI_SCK, state));
  EXPECT_EQ(SafetyPinState::SAFE_PIN_LOW, state);
  ASSERT_TRUE(bridge::hal::applyDefaultSafetyPinState(PIN_SPI_MISO, state));
  EXPECT_EQ(SafetyPinState::SAFE_PIN_INPUT, state);
  ASSERT_TRUE(bridge::hal::applyDefaultSafetyPinState(PIN_WIRE_SDA, state));
  EXPECT_EQ(SafetyPinState::SAFE_PIN_INPUT_PULLUP, state);

  bridge::test::fault::reset();
  resetArduinoStubPinStates();
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_OUTPUT_PIN_UNAVAILABLE);
  ASSERT_TRUE(bridge::hal::applyDefaultSafetyPinState(2U, state));
  EXPECT_EQ(SafetyPinState::SAFE_PIN_INPUT_PULLUP, state);
  EXPECT_EQ(INPUT_PULLUP, g_arduino_stub_pin_states[2U].mode);
  bridge::test::fault::reset();

  EXPECT_FALSE(bridge::hal::applyDefaultSafetyPinState(
      bridge::hal::digitalPinCount(), state));
}

TEST_F(BridgeEdgePathsFixture, AllTimersExpireAndEnterFault) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0, nullptr);
  auto& ba = TestAccessor::create(Bridge);
  ba.startTimersForCoverage();
  ba.advanceTimerClock(300000U);

  // The startup handshake deadline must move the FSM into its fault state.
  EXPECT_TRUE(ba.isFault());
}

TEST_F(BridgeEdgePathsFixture, ReinitializationCancelsPendingTimers) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0, nullptr);
  auto& ba = TestAccessor::create(Bridge);

  ba.startTimersForCoverage();
  ba.startBootloaderTimerForCoverage();
  ba.setPendingBaudrate(57600U);
  char oversized_secret[256];
  memset(oversized_secret, 'x', sizeof(oversized_secret));
  oversized_secret[sizeof(oversized_secret) - 1U] = '\0';
  Bridge.begin(0U, oversized_secret);  // Fail after runtime reinitialization.

  EXPECT_EQ(0U, ba.pendingBaudrate());
  ba.setIdle();
  ba.setTxEnabled(true);
  ba.advanceTimerClock(300000U);
  EXPECT_TRUE(ba.isTxEnabled());
}

TEST_F(BridgeEdgePathsFixture, ReinitializationCancelsBootloaderTimer) {
  const pid_t pid = fork();
  if (pid == 0) {
    BiStream stream;
    reset_bridge_core(Bridge, stream, 0, nullptr);
    auto& ba = TestAccessor::create(Bridge);
    ba.startBootloaderTimerForCoverage();
    char oversized_secret[256];
    memset(oversized_secret, 'x', sizeof(oversized_secret));
    oversized_secret[sizeof(oversized_secret) - 1U] = '\0';
    Bridge.begin(0U, oversized_secret);  // Early return must cancel old timer.
    ba.advanceTimerClock(bridge::config::BOOTLOADER_DELAY_MS + 100U);
    _exit(1);
  }
  int status = 0;
  waitpid(pid, &status, 0);
  EXPECT_TRUE(WIFEXITED(status));
  EXPECT_EQ(1, WEXITSTATUS(status));
}

TEST_F(BridgeEdgePathsFixture, BootloaderTimerAndHalCoverage) {
  pid_t pid = fork();
  if (pid == 0) {
    BiStream stream;
    reset_bridge_core(Bridge, stream, 0, nullptr);
    auto& ba = TestAccessor::create(Bridge);
    ba.startBootloaderTimerForCoverage();
    ba.advanceTimerClock(bridge::config::BOOTLOADER_DELAY_MS + 100U);
    _exit(1);
  }
  int status = 0;
  waitpid(pid, &status, 0);
  EXPECT_TRUE(WIFEXITED(status));
  EXPECT_EQ(0, WEXITSTATUS(status));
}

template <size_t N>
size_t build_encrypted_hdlc_frame(TestAccessor& ba, uint64_t address,
                                  uint64_t counter,
                                  pw::span<const uint8_t> plaintext,
                                  std::array<uint8_t, N>& out_hdlc,
                                  bool corrupt_tag = false) {
  std::array<uint8_t, rpc::RPC_AEAD_NONCE_SIZE> nonce = {};
  std::array<uint8_t, 1U + rpc::RPC_AEAD_COUNTER_SIZE> aad = {};
  std::array<uint8_t, 256> envelope = {};
  aad[0] = static_cast<uint8_t>(address);
  for (size_t i = 0; i < rpc::RPC_AEAD_COUNTER_SIZE; ++i) {
    const size_t shift = (rpc::RPC_AEAD_COUNTER_SIZE - 1U - i) * 8U;
    const uint8_t b = static_cast<uint8_t>(counter >> shift);
    envelope[i] = b;
    nonce[4U + i] = b;
    aad[1U + i] = b;
  }
  auto ct = pw::span<uint8_t>(envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE,
                              plaintext.size());
  auto tag = pw::span<uint8_t>(
      envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE + plaintext.size(),
      rpc::RPC_AEAD_TAG_SIZE);
  rpc::security::aead_encrypt(ba.rxAeadKey(), nonce, aad, plaintext, ct, tag);
  if (corrupt_tag) {
    tag[0] ^= 0xFFU;
  }
  const size_t env_len =
      rpc::RPC_AEAD_COUNTER_SIZE + plaintext.size() + rpc::RPC_AEAD_TAG_SIZE;
  return TestHdlc::encodeUIFrame(
      address, pw::span<const uint8_t>(envelope.data(), env_len), out_hdlc);
}

TEST_F(BridgeEdgePathsFixture, EncryptedHdlcAndSessionEdgePaths) {
  BiStream stream;
  const char* long_secret =
      "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdefX";
  Bridge.setStream(stream);
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, long_secret);
  auto& ba = TestAccessor::create(Bridge);
  EXPECT_FALSE(ba.isTxEnabled());

  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0xCD, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSynchronized());
  EXPECT_TRUE(ba.isSessionKeysReady());

  const uint8_t msg_bytes[] = {'O', 'K'};
  const bool console_sent = Bridge.sendConsoleStream(
      pw::span<const uint8_t>(msg_bytes, sizeof(msg_bytes)));
  const bool log_sent = Bridge.sendLogStream(
      pw::span<const uint8_t>(msg_bytes, sizeof(msg_bytes)));
  EXPECT_TRUE(console_sent);
  EXPECT_TRUE(log_sent);

  Console.begin();
  std::array<uint8_t, 256> hdlc_buf = {};
  size_t hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_CONSOLE, 1U,
      pw::span<const uint8_t>(msg_bytes, sizeof(msg_bytes)), hdlc_buf);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));
  EXPECT_EQ('O', Console.read());
  EXPECT_EQ('K', Console.read());

  hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_CONSOLE, 2U,
      pw::span<const uint8_t>(msg_bytes, sizeof(msg_bytes)), hdlc_buf, true);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));

  ba.setSessionKeysReady(false);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));
  ba.setSessionKeysReady(true);

  const uint8_t bad_rpc_inner[] = {0xFF, 0xFF};
  hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_RPC, 2U,
      pw::span<const uint8_t>(bad_rpc_inner, sizeof(bad_rpc_inner)), hdlc_buf);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));

  pw::rpc::internal::Packet sync_pkt(
      pw::rpc::internal::pwpb::PacketType::REQUEST, 1, kSysSvc,
      pw::tokenizer::Hash("LinkSync"), 1, pw::ConstByteSpan());
  uint8_t pkt_buf[64];
  auto enc_sync = sync_pkt.Encode(pw::as_writable_bytes(pw::span(pkt_buf)));
  ASSERT_TRUE(enc_sync.ok());
  hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_RPC, 3U,
      pw::span<const uint8_t>(pkt_buf, enc_sync.value().size()), hdlc_buf);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));

  ba.clearSynchronized();
  ba.setSessionKeysReady(true);
  pw::rpc::internal::Packet ver_pkt(
      pw::rpc::internal::pwpb::PacketType::REQUEST, 1, kSysSvc,
      pw::tokenizer::Hash("GetVersion"), 1, pw::ConstByteSpan());
  auto enc_ver = ver_pkt.Encode(pw::as_writable_bytes(pw::span(pkt_buf)));
  ASSERT_TRUE(enc_ver.ok());
  hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_RPC, 4U,
      pw::span<const uint8_t>(pkt_buf, enc_ver.value().size()), hdlc_buf);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));
  EXPECT_FALSE(ba.isSynchronized());

  ba.setSynchronized();
  ba.setSessionKeysReady(true);
  hdlc_len = build_encrypted_hdlc_frame(
      ba, rpc::RPC_HDLC_ADDRESS_RPC, 5U,
      pw::span<const uint8_t>(pkt_buf, enc_ver.value().size()), hdlc_buf);
  ba.feedHdlcBytes(pw::span<const uint8_t>(hdlc_buf.data(), hdlc_len));
  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));
  EXPECT_FALSE(ba.isSessionKeysReady());

  ba.setSessionKeysReady(true);
  std::array<uint8_t, 10> small_env = {};
  std::array<uint8_t, 24> exact_env = {};
  // One byte past the largest payload whose counter || ciphertext || tag fits
  // the peer's RX buffer.
  std::array<uint8_t, bridge::config::RX_BUFFER_SIZE -
                          rpc::RPC_AEAD_COUNTER_SIZE - rpc::RPC_AEAD_TAG_SIZE +
                          1U>
      oversized_payload = {};
  EXPECT_FALSE(ba.invokeChannelSend(
                     pw::as_bytes(pw::span<const uint8_t>(oversized_payload)))
                   .ok());
  ba.setTxAeadCounter(UINT64_MAX);
  EXPECT_FALSE(ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(
                                        msg_bytes, sizeof(msg_bytes))))
                   .ok());
  ba.setTxAeadCounter(0U);
  ba.setSessionKeysReady(false);
  EXPECT_FALSE(ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(
                                        msg_bytes, sizeof(msg_bytes))))
                   .ok());

  pw::span<uint8_t> plain_out;
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(1U, exact_env, plain_out));
  ba.setSessionKeysReady(true);
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(256U, exact_env, plain_out));
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(1U, small_env, plain_out));
  std::array<uint8_t, bridge::config::RX_BUFFER_SIZE + 32U> huge_env = {};
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(1U, huge_env, plain_out));
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(1U, exact_env, plain_out));
  exact_env[7] = 2U;
  ba.setRxAeadCounter(5U);
  EXPECT_FALSE(ba.invokeDecryptHdlcFrame(1U, exact_env, plain_out));

  ba.setNullStream();
  const uint8_t dummy_byte = 0x01;
  const pw::Status send_status =
      ba.invokeChannelSend(pw::as_bytes(pw::span(&dummy_byte, 1U)));
  EXPECT_FALSE(send_status.ok());
}

// Raw console and log frames keep the same AEAD envelope, while the
// upstream Pigweed Encoder owns HDLC framing and CRC generation.
TEST_F(BridgeEdgePathsFixture, EncryptedRawStreamsUseUpstreamHdlcEncoder) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x29, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  ASSERT_TRUE(ba.isSessionKeysReady());

  const std::array<uint8_t, 2> payload = {'O', 'K'};
  const auto verify_frame = [&](uint64_t address) {
    pw::hdlc::DecoderBuffer<128> decoder;
    pw::Result<pw::hdlc::Frame> decoded = pw::Status::NotFound();
    for (size_t i = 0; i < stream.tx_buf.len && !decoded.ok(); ++i) {
      decoded = decoder.Process(
          static_cast<pw::ByteSpan::element_type>(stream.tx_buf.data[i]));
    }
    ASSERT_TRUE(decoded.ok());
    const pw::hdlc::Frame& frame = decoded.value();
    EXPECT_EQ(address, frame.address());
    const auto envelope = pw::span<const uint8_t>(
        reinterpret_cast<const uint8_t*>(frame.data().data()),
        frame.data().size());
    constexpr size_t kOverhead =
        rpc::RPC_AEAD_COUNTER_SIZE + rpc::RPC_AEAD_TAG_SIZE;
    ASSERT_EQ(payload.size() + kOverhead, envelope.size());

    std::array<uint8_t, rpc::RPC_AEAD_NONCE_SIZE> nonce{};
    std::array<uint8_t, 1U + rpc::RPC_AEAD_COUNTER_SIZE> aad{};
    aad[0] = static_cast<uint8_t>(address);
    constexpr uint64_t kCounter = 1U;
    for (size_t i = 0; i < rpc::RPC_AEAD_COUNTER_SIZE; ++i) {
      const size_t shift = (rpc::RPC_AEAD_COUNTER_SIZE - 1U - i) * 8U;
      const uint8_t byte = static_cast<uint8_t>(kCounter >> shift);
      nonce[4U + i] = byte;
      aad[1U + i] = byte;
    }
    EXPECT_EQ(0, memcmp(envelope.data(), aad.data() + 1U,
                        rpc::RPC_AEAD_COUNTER_SIZE));
    std::array<uint8_t, 2U> expected_ciphertext{};
    std::array<uint8_t, rpc::RPC_AEAD_TAG_SIZE> expected_tag{};
    EXPECT_TRUE(rpc::security::aead_encrypt(
        ba.txAeadKey(), nonce, aad,
        pw::span<const uint8_t>(payload.data(), payload.size()),
        expected_ciphertext, expected_tag));
    EXPECT_EQ(0, memcmp(envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE,
                        expected_ciphertext.data(), payload.size()));
    EXPECT_EQ(
        0, memcmp(envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE + payload.size(),
                  expected_tag.data(), expected_tag.size()));
  };

  stream.clear();
  ba.setTxAeadCounter(0U);
  ASSERT_TRUE(Bridge.sendConsoleStream(
      pw::span<const uint8_t>(payload.data(), payload.size())));
  verify_frame(rpc::RPC_HDLC_ADDRESS_CONSOLE);

  stream.clear();
  ba.setTxAeadCounter(0U);
  ASSERT_TRUE(Bridge.sendLogStream(
      pw::span<const uint8_t>(payload.data(), payload.size())));
  verify_frame(rpc::RPC_HDLC_ADDRESS_LOG);
}

// Regression: AEAD transforms the RPC packet before Pigweed's upstream
// RpcChannelOutput applies HDLC framing. The wire envelope must match one-shot
// ChaCha20-Poly1305 exactly.
TEST_F(BridgeEdgePathsFixture,
       EncryptedFrameUsesUpstreamHdlcAndMatchesOneShotAead) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x5A, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSessionKeysReady());

  stream.clear();
  constexpr uint64_t kPreviousCounter = 41U;
  ba.setTxAeadCounter(kPreviousCounter);
  // Exercise a full-size encrypted RPC payload.
  std::array<uint8_t, 100> payload = {};
  for (size_t i = 0; i < payload.size(); ++i) {
    payload[i] = static_cast<uint8_t>(i * 7U + 3U);
  }
  EXPECT_TRUE(
      ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(payload)))
          .ok());

  // pw::hdlc::Frame is only constructible by the Decoder, so keep the
  // decoder's Result and stop at the first complete frame.
  pw::hdlc::DecoderBuffer<1024> decoder;
  pw::Result<pw::hdlc::Frame> decoded = pw::Status::NotFound();
  for (size_t i = 0; i < stream.tx_buf.len && !decoded.ok(); ++i) {
    decoded = decoder.Process(
        static_cast<pw::ByteSpan::element_type>(stream.tx_buf.data[i]));
  }
  ASSERT_TRUE(decoded.ok());
  const pw::hdlc::Frame& frame = decoded.value();
  EXPECT_EQ(rpc::RPC_HDLC_ADDRESS_RPC, frame.address());
  const auto envelope = pw::span<const uint8_t>(
      reinterpret_cast<const uint8_t*>(frame.data().data()),
      frame.data().size());
  EXPECT_EQ(static_cast<uint32_t>(rpc::RPC_AEAD_COUNTER_SIZE + payload.size() +
                                  rpc::RPC_AEAD_TAG_SIZE),
            static_cast<uint32_t>(envelope.size()));

  const uint64_t counter = kPreviousCounter + 1U;
  std::array<uint8_t, rpc::RPC_AEAD_NONCE_SIZE> nonce = {};
  std::array<uint8_t, 1U + rpc::RPC_AEAD_COUNTER_SIZE> aad = {};
  aad[0] = static_cast<uint8_t>(rpc::RPC_HDLC_ADDRESS_RPC);
  for (size_t i = 0; i < rpc::RPC_AEAD_COUNTER_SIZE; ++i) {
    const size_t shift = (rpc::RPC_AEAD_COUNTER_SIZE - 1U - i) * 8U;
    const uint8_t counter_byte = static_cast<uint8_t>(counter >> shift);
    nonce[4U + i] = counter_byte;
    aad[1U + i] = counter_byte;
  }
  std::array<uint8_t, 100> expected_ciphertext = {};
  std::array<uint8_t, rpc::RPC_AEAD_TAG_SIZE> expected_tag = {};
  EXPECT_TRUE(rpc::security::aead_encrypt(ba.txAeadKey(), nonce, aad, payload,
                                          expected_ciphertext, expected_tag));
  EXPECT_EQ(
      0, memcmp(aad.data() + 1U, envelope.data(), rpc::RPC_AEAD_COUNTER_SIZE));
  EXPECT_EQ(0, memcmp(expected_ciphertext.data(),
                      envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE,
                      expected_ciphertext.size()));
  EXPECT_EQ(
      0, memcmp(expected_tag.data(),
                envelope.data() + rpc::RPC_AEAD_COUNTER_SIZE + payload.size(),
                expected_tag.size()));
}

// Regression (ADR-0005): a recorded LinkSync replayed after a forced
// LinkReset used to derive the same session keys (keys depended only on the
// host nonce), so captured frames were accepted again. With the MCU nonce the
// replay must yield different keys in both directions.
TEST_F(BridgeEdgePathsFixture, ReplayedLinkSyncDerivesFreshKeys) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x77, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;

  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSessionKeysReady());
  std::array<uint8_t, rpc::RPC_AEAD_KEY_SIZE> first_rx = {};
  std::array<uint8_t, rpc::RPC_AEAD_KEY_SIZE> first_tx = {};
  std::copy(ba.rxAeadKey().begin(), ba.rxAeadKey().end(), first_rx.begin());
  std::copy(ba.txAeadKey().begin(), ba.txAeadKey().end(), first_tx.begin());

  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));
  EXPECT_FALSE(ba.isSessionKeysReady());

  // Replay the identical recorded host LinkSync.
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSessionKeysReady());
  EXPECT_FALSE(
      std::equal(first_rx.begin(), first_rx.end(), ba.rxAeadKey().begin()));
  EXPECT_FALSE(
      std::equal(first_tx.begin(), first_tx.end(), ba.txAeadKey().begin()));
}

// Accepts at most `budget` bytes in total, then reports short writes.
class WriteBudgetStream : public Stream {
 public:
  explicit WriteBudgetStream(size_t budget) : budget_(budget) {}
  size_t write(uint8_t c) override { return write(&c, 1U); }
  size_t write(const uint8_t* b, size_t s) override {
    (void)b;
    const size_t accepted = s < budget_ ? s : budget_;
    budget_ -= accepted;
    written_ += accepted;
    return accepted;
  }
  int available() override { return 0; }
  int read() override { return -1; }
  int peek() override { return -1; }
  void flush() override {}
  size_t written() const { return written_; }

 private:
  size_t budget_;
  size_t written_ = 0U;
};

// A short write anywhere in the upstream HDLC frame must make the send fail.
TEST_F(BridgeEdgePathsFixture, EncryptedFrameUpstreamHdlcFailsOnShortWrite) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x3C, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_TRUE(ba.isSessionKeysReady());

  // 40-byte RPC packet plus AEAD envelope.
  std::array<uint8_t, 40> payload = {};
  payload.fill(0x11U);

  WriteBudgetStream unlimited(4096U);
  Bridge.setStream(unlimited);
  ba.setTxAeadCounter(0U);
  EXPECT_TRUE(
      ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(payload)))
          .ok());
  const size_t frame_size = unlimited.written();
  EXPECT_TRUE(frame_size > rpc::RPC_AEAD_COUNTER_SIZE + payload.size() +
                               rpc::RPC_AEAD_TAG_SIZE);

  for (size_t budget = 0U; budget < frame_size; ++budget) {
    WriteBudgetStream limited(budget);
    Bridge.setStream(limited);
    ba.setTxAeadCounter(0U);
    EXPECT_FALSE(
        ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(payload)))
            .ok());
  }

  WriteBudgetStream exact(frame_size);
  Bridge.setStream(exact);
  ba.setTxAeadCounter(0U);
  EXPECT_TRUE(
      ba.invokeChannelSend(pw::as_bytes(pw::span<const uint8_t>(payload)))
          .ok());
  Bridge.setStream(stream);
}

}  // namespace

namespace {
pw::Status g_edge_last_status = pw::OkStatus();
size_t g_edge_status_calls = 0U;
void capture_edge_status(pw::Status s, pw::span<const uint8_t>) {
  g_edge_last_status = s;
  ++g_edge_status_calls;
}
}  // namespace

TEST_F(BridgeEdgePathsFixture, TestSupportBufferAndRpcCodecBoundaryPaths) {
  // Fixed-capacity buffer success, exhaustion, null-source, and invalid-cursor
  // branches are exercised directly instead of depending on incidental use.
  ByteBuffer<4> buffer;
  EXPECT_EQ(0U, buffer.remaining());
  EXPECT_EQ(-1, buffer.read_byte());
  EXPECT_EQ(-1, buffer.peek_byte());
  EXPECT_FALSE(buffer.append(nullptr, 1U));

  const std::array<uint8_t, 4U> bytes = {1U, 2U, 3U, 4U};
  EXPECT_TRUE(buffer.append(bytes.data(), bytes.size()));
  EXPECT_FALSE(buffer.append(bytes.data(), 1U));
  EXPECT_EQ(4U, buffer.remaining());
  EXPECT_EQ(1, buffer.peek_byte());
  EXPECT_EQ(1, buffer.read_byte());
  EXPECT_EQ(3U, buffer.remaining());
  buffer.pos = buffer.len + 1U;
  EXPECT_EQ(0U, buffer.remaining());
  EXPECT_EQ(-1, buffer.peek_byte());
  EXPECT_EQ(-1, buffer.read_byte());

  // Exercise the Pigweed HDLC writer's bounded-output failure and success.
  std::array<uint8_t, 2U> tiny_frame{};
  EXPECT_EQ(0U, TestHdlc::encodeUIFrame(1U, pw::span<const uint8_t>(bytes),
                                        tiny_frame));
  std::array<uint8_t, 64U> frame{};
  const size_t frame_size =
      TestHdlc::encodeUIFrame(1U, pw::span<const uint8_t>(bytes), frame);
  ASSERT_GT(frame_size, 0U);

  ByteBuffer<64U> input;
  size_t cursor = 0U;
  pw::hdlc::DecoderBuffer<1024> decoder;
  std::optional<pw::hdlc::Frame> decoded_frame;
  EXPECT_FALSE(
      extract_next_valid_hdlc_frame(input, cursor, decoder, decoded_frame));
  ASSERT_TRUE(input.append(frame.data(), frame_size));
  // A malformed byte is skipped before the valid frame is returned.
  input.clear();
  const uint8_t malformed_hdlc_byte = 0x01U;
  ASSERT_TRUE(input.push(malformed_hdlc_byte));
  ASSERT_TRUE(input.append(frame.data(), frame_size));
  cursor = 0U;
  EXPECT_TRUE(
      extract_next_valid_hdlc_frame(input, cursor, decoder, decoded_frame));

  // Packet and frame encoders report bounded-buffer failures as length zero.
  std::array<uint8_t, 64U> packet_buffer{};
  EXPECT_EQ(0U, build_rpc_packet(pw::rpc::internal::pwpb::PacketType::REQUEST,
                                 1U, 2U, pw::span<const uint8_t>(),
                                 packet_buffer.data(), 0U));
  EXPECT_GT(build_rpc_packet(pw::rpc::internal::pwpb::PacketType::REQUEST, 1U,
                             2U, pw::span<const uint8_t>(),
                             packet_buffer.data(), packet_buffer.size()),
            0U);
  EXPECT_EQ(
      0U, build_hdlc_rpc_frame(1U, pw::rpc::internal::pwpb::PacketType::REQUEST,
                               1U, 2U, pw::span<const uint8_t>(), tiny_frame));
  std::array<uint8_t, 64U> hdlc_buffer{};
  EXPECT_GT(
      build_hdlc_rpc_frame(1U, pw::rpc::internal::pwpb::PacketType::REQUEST, 1U,
                           2U, pw::span<const uint8_t>(), hdlc_buffer),
      0U);

  // A payload larger than the helper's fixed packet scratch cannot be encoded.
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  std::array<uint8_t, 600U> oversized_payload{};
  EXPECT_EQ(0U, send_hdlc_rpc(ba, 1U, 2U, oversized_payload,
                              pw::rpc::internal::pwpb::PacketType::REQUEST));

  rpc_pb_PinMode pin_mode = rpc_pb_PinMode_init_default;
  pin_mode.pin = 7U;
  pin_mode.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  EXPECT_EQ(0U, (send_rpc_request<rpc_pb_PinMode, 1U>(
                    ba, 1U, 2U, rpc_pb_PinMode_fields, pin_mode)));
  invoke_rpc_response<rpc_pb_PinMode, 1U>(ba, 1U, 2U, rpc_pb_PinMode_fields,
                                          pin_mode);

  // The decoder must skip both non-RPC payloads and valid non-response RPCs.
  stream.tx_buf.clear();
  const std::array<uint8_t, 2U> not_rpc = {0xFFU, 0xFEU};
  const size_t invalid_packet_frame =
      TestHdlc::encodeUIFrame(1U, pw::span<const uint8_t>(not_rpc), frame);
  ASSERT_GT(invalid_packet_frame, 0U);
  ASSERT_TRUE(stream.tx_buf.append(frame.data(), invalid_packet_frame));
  rpc_pb_PinMode decoded_message = rpc_pb_PinMode_init_default;
  EXPECT_FALSE(
      decode_tx_response(stream, rpc_pb_PinMode_fields, decoded_message));

  stream.tx_buf.clear();
  const size_t request_frame =
      build_hdlc_rpc_frame(1U, pw::rpc::internal::pwpb::PacketType::REQUEST, 1U,
                           2U, pw::span<const uint8_t>(), frame);
  ASSERT_GT(request_frame, 0U);
  ASSERT_TRUE(stream.tx_buf.append(frame.data(), request_frame));
  EXPECT_FALSE(
      decode_tx_response(stream, rpc_pb_PinMode_fields, decoded_message));

  // A valid Pigweed RESPONSE reaches Nanopb decoding and updates the output.
  stream.tx_buf.clear();
  rpc_pb_PinMode expected_response = rpc_pb_PinMode_init_default;
  expected_response.pin = 9U;
  expected_response.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  std::array<uint8_t, 64U> response_payload{};
  pb_ostream_t response_stream =
      pb_ostream_from_buffer(response_payload.data(), response_payload.size());
  ASSERT_TRUE(
      pb_encode(&response_stream, rpc_pb_PinMode_fields, &expected_response));
  const size_t response_frame = build_hdlc_rpc_frame(
      1U, pw::rpc::internal::pwpb::PacketType::RESPONSE, 1U, 2U,
      pw::span<const uint8_t>(response_payload.data(),
                              response_stream.bytes_written),
      frame, 1U);
  ASSERT_GT(response_frame, 0U);
  ASSERT_TRUE(stream.tx_buf.append(frame.data(), response_frame));
  EXPECT_TRUE(
      decode_tx_response(stream, rpc_pb_PinMode_fields, decoded_message));
  EXPECT_EQ(expected_response.pin, decoded_message.pin);
  EXPECT_EQ(expected_response.mode, decoded_message.mode);

  // The test accessor's optional/shared-secret and bounded-subscription paths.
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> nonce{};
  std::array<uint8_t, rpc::RPC_HANDSHAKE_TAG_LENGTH> tag{};
  ba.computeHandshakeTag(nonce.data(), nonce.size(), tag.data());
  const std::array<uint8_t, 8U> secret = {'t', 'e', 's', 't',
                                          '-', 'k', 'e', 'y'};
  ba.setSharedSecret(secret);
  ba.computeHandshakeTag(nonce.data(), nonce.size() - 1U, tag.data());
  ba.computeHandshakeTag(nonce.data(), nonce.size(), tag.data());
  ba.setSubscriptionActive(999U, true);
  ba.setSubscriptionLastValue(999U, 1U);
  ba.setSubscriptionLastReportMs(999U, 1U);
  EXPECT_EQ(-1, ba.subscriptionLastValueForPin(255U));
  ba.setIdle();

  // Channel zero is normalized to Pigweed's default channel before processing.
  pw::rpc::internal::Packet response(
      pw::rpc::internal::pwpb::PacketType::RESPONSE, 0U, 1U, 2U, 1U,
      pw::as_bytes(pw::span<const uint8_t>()));
  ba.invokeRpcResponse(response);
}

// A subscribed input that rises must be reported and become the new baseline.
TEST_F(BridgeEdgePathsFixture, PinSubscriptionReportsRisingEdge) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  constexpr uint8_t kPin = 7U;

  g_arduino_stub_pin_states[kPin].value = LOW;
  rpc_pb_PinSubscribeRequest sub = rpc_pb_PinSubscribeRequest_init_default;
  sub.pin = kPin;
  sub.mode = rpc_pb_PinModeType_PIN_INPUT;
  sub.interval_ms = 10;
  sub.hysteresis = 1;
  sub.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub);
  EXPECT_EQ(0, ba.subscriptionLastValueForPin(kPin));

  g_arduino_stub_pin_states[kPin].value = HIGH;
  ba.setSubscriptionLastReportMs(0, bridge::hal::nowMillis() - 20U);
  ba.invokeSubscriptionTask();
  EXPECT_EQ(1, ba.subscriptionLastValueForPin(kPin));

  g_arduino_stub_pin_states[kPin].value = LOW;
}

// Without a shared secret, a plaintext RPC frame that is not a valid
// pw_rpc packet must be rejected with INVALID_ARGUMENT and not dispatched.
TEST_F(BridgeEdgePathsFixture, PlaintextMalformedRpcFrameIsRejected) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  g_edge_status_calls = 0U;
  Bridge.onStatus(BridgeClass::StatusHandler(capture_edge_status));

  const std::array<uint8_t, 2> garbage = {0xFFU, 0xFFU};
  pw::stream::MemoryWriterBuffer<32> frame;
  EXPECT_TRUE(pw::hdlc::WriteUIFrame(rpc::RPC_HDLC_ADDRESS_RPC,
                                     pw::as_bytes(pw::span(garbage)), frame)
                  .ok());
  ba.feedHdlcBytes(pw::span<const uint8_t>(
      reinterpret_cast<const uint8_t*>(frame.data()), frame.bytes_written()));

  EXPECT_EQ(1U, g_edge_status_calls);
  EXPECT_EQ(static_cast<int>(pw::Status::InvalidArgument().code()),
            static_cast<int>(g_edge_last_status.code()));
  EXPECT_TRUE(Bridge.isSynchronized());
  Bridge.onStatus(BridgeClass::StatusHandler());
}

// Only HardwareSerial ports (selected by type) are re-clocked on baudrate
// changes; generic streams must never be treated as a UART.
TEST_F(BridgeEdgePathsFixture, SetStreamSelectsHardwareSerialByType) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  EXPECT_EQ(nullptr, ba.hardwareSerial());

  Bridge.setStream(Serial);
  EXPECT_EQ(&Serial, ba.hardwareSerial());

  Bridge.setStream(stream);
  EXPECT_EQ(nullptr, ba.hardwareSerial());

  BridgeClass uart_bridge(Serial);
  auto& uart_ba = TestAccessor::create(uart_bridge);
  EXPECT_EQ(&Serial, uart_ba.hardwareSerial());
}

// With a live stream but TX disabled (e.g. after entering the safe state) the
// console must not emit frames.
TEST_F(BridgeEdgePathsFixture, ConsoleStreamBlockedWhileTxDisabled) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  const std::array<uint8_t, 2> msg = {'h', 'i'};
  EXPECT_TRUE(Bridge.sendConsoleStream(msg));

  ba.setTxEnabled(false);
  EXPECT_FALSE(Bridge.sendConsoleStream(msg));
}

// Pin events are only emitted on a synchronized link, even with TX enabled.
TEST_F(BridgeEdgePathsFixture, PinEventBlockedWhileUnsynchronized) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setTxEnabled(true);
  ba.clearSynchronized();
  EXPECT_TRUE(ba.isTxEnabled());
  EXPECT_FALSE(Bridge.isSynchronized());
  EXPECT_FALSE(Bridge.sendPinEvent(13, 1));
}

// Log stream frames must respect FLAG_TX_ENABLED just like console stream
// frames.
TEST_F(BridgeEdgePathsFixture, LogStreamBlockedWhileTxDisabled) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  const std::array<uint8_t, 3> msg = {'l', 'o', 'g'};
  EXPECT_TRUE(Bridge.sendLogStream(msg));

  ba.setTxEnabled(false);
  EXPECT_FALSE(Bridge.sendLogStream(msg));
}

// Server-bound RPC frames addressing an unknown channel ID fail inside
// pw::rpc::Server::ProcessPacket and report their status through onStatus.
TEST_F(BridgeEdgePathsFixture, UnknownChannelRpcFrameEmitsServerErrorStatus) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  g_edge_last_status = pw::OkStatus();
  g_edge_status_calls = 0U;
  Bridge.onStatus(BridgeClass::StatusHandler(capture_edge_status));

  EXPECT_TRUE(send_hdlc_rpc(ba, pw::tokenizer::Hash("rpc.pb.SystemService"),
                            pw::tokenizer::Hash("GetVersion"), {},
                            pw::rpc::internal::pwpb::PacketType::REQUEST, 1U,
                            99U) > 0);
  EXPECT_EQ(1U, g_edge_status_calls);
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(g_edge_last_status.code()));
  Bridge.onStatus(BridgeClass::StatusHandler());
}

// Before session keys are established on an authenticated link, malformed
// non-RPC HDLC payloads on the RPC address must fail closed into safe state.
TEST_F(BridgeEdgePathsFixture, PreHandshakeMalformedRpcFrameEntersSafeState) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0, "top-secret-key");
  auto& ba = TestAccessor::create(Bridge);

  g_edge_last_status = pw::OkStatus();
  g_edge_status_calls = 0U;
  Bridge.onStatus(BridgeClass::StatusHandler(capture_edge_status));

  const std::array<uint8_t, 3> garbage = {0xFFU, 0xFFU, 0xFFU};
  pw::stream::MemoryWriterBuffer<32> frame;
  EXPECT_TRUE(pw::hdlc::WriteUIFrame(rpc::RPC_HDLC_ADDRESS_RPC,
                                     pw::as_bytes(pw::span(garbage)), frame)
                  .ok());
  ba.feedHdlcBytes(pw::span<const uint8_t>(
      reinterpret_cast<const uint8_t*>(frame.data()), frame.bytes_written()));

  EXPECT_EQ(1U, g_edge_status_calls);
  EXPECT_EQ(static_cast<int>(pw::Status::Unauthenticated().code()),
            static_cast<int>(g_edge_last_status.code()));
  EXPECT_FALSE(ba.isTxEnabled());
  Bridge.onStatus(BridgeClass::StatusHandler());
}

TEST_F(BridgeEdgePathsFixture,
       SubscriptionClosePullupHandoffAndMiscEdgeContracts) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  resetArduinoStubPinStates();

  const uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  const uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");

  // 1. INPUT_PULLUP / OUTPUT_HIGH / PWM_HIGH -> OUTPUT must preserve HIGH
  // latch (no low glitch).
  rpc_pb_PinMode mode_pu = rpc_pb_PinMode_init_default;
  mode_pu.pin = 7U;
  mode_pu.mode = rpc_pb_PinModeType_PIN_INPUT_PULLUP;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, mode_pu);
  rpc_pb_PinMode mode_out = rpc_pb_PinMode_init_default;
  mode_out.pin = 7U;
  mode_out.mode = rpc_pb_PinModeType_PIN_OUTPUT;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, mode_out);
  EXPECT_EQ(OUTPUT, g_arduino_stub_pin_states[7U].mode);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[7U].value);

  rpc_pb_DigitalWrite dw_high = rpc_pb_DigitalWrite_init_default;
  dw_high.pin = 8U;
  dw_high.value = 1U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("DigitalWrite"),
                       rpc_pb_DigitalWrite_fields, dw_high);
  mode_out.pin = 8U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, mode_out);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[8U].value);

  rpc_pb_AnalogWrite aw_high = rpc_pb_AnalogWrite_init_default;
  aw_high.pin = 9U;
  aw_high.value = 128U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("AnalogWrite"),
                       rpc_pb_AnalogWrite_fields, aw_high);
  mode_out.pin = 9U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SetPinMode"),
                       rpc_pb_PinMode_fields, mode_out);
  EXPECT_EQ(HIGH, g_arduino_stub_pin_states[9U].value);

  // 2. Single INPUT_PULLUP subscription ticks and unsubscribing the last
  // active pin finishes the server stream writer.
  bridge::test::fault::advance_clock_ms(100U);
  rpc_pb_PinSubscribeRequest sub = rpc_pb_PinSubscribeRequest_init_default;
  sub.pin = 6U;
  sub.mode = rpc_pb_PinModeType_PIN_INPUT_PULLUP;
  sub.interval_ms = 10U;
  sub.hysteresis = 1U;
  sub.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub);
  g_arduino_stub_pin_states[6U].value = HIGH;
  stream.tx_buf.clear();
  ba.invokeSubscriptionTask();
  EXPECT_GT(stream.tx_buf.len, 0U);
  EXPECT_EQ(1, ba.subscriptionLastValueForPin(6U));

  sub.enabled = false;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, sub);
  EXPECT_FALSE(Bridge.sendPinEvent(6U, 1U));

  // 3. HardwareSerial baudrate path in Bridge.begin().
  ba.setHardwareSerial(&Serial);
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, nullptr);
  EXPECT_TRUE(Bridge.isPostPassed());

  // 4. HAL fillLinkNonce rejects undersized output buffer.
  const std::array<uint8_t, 4> secret = {'k', 'e', 'y', '!'};
  std::array<uint8_t, 4> short_nonce = {};
  EXPECT_FALSE(bridge::hal::fillLinkNonce(secret, short_nonce));

  // 5. Mailbox._enqueue ignores empty payloads without invoking the callback.
  Mailbox.onLost();
  g_edge_mailbox_calls = 0U;
  Mailbox.registerMessageCallback(
      MailboxClass::MessageCallback(on_edge_mailbox_msg));
  Mailbox._enqueue(pw::span<const uint8_t>());
  Mailbox.process();
  EXPECT_EQ(0U, g_edge_mailbox_calls);
  Mailbox.registerMessageCallback(MailboxClass::MessageCallback());

  // 6. Plaintext LinkReset on unsynchronized authenticated link is accepted
  // without entering safe state (unlike client-bound packets or arbitrary
  // RPCs).
  reset_bridge_core(Bridge, stream, 0U, "shared-secret");
  auto& auth_ba = TestAccessor::create(Bridge);
  EXPECT_FALSE(auth_ba.isSynchronized());
  EXPECT_TRUE(auth_ba.isTxEnabled());
  feed_rpc_request(auth_ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));
  EXPECT_TRUE(auth_ba.isTxEnabled());

  // Plaintext RESPONSE packet (client destination) before handshake fails
  // closed into safe state.
  send_hdlc_rpc(auth_ba, kSysSvc, pw::tokenizer::Hash("LinkSync"), {},
                pw::rpc::internal::pwpb::PacketType::RESPONSE);
  EXPECT_FALSE(auth_ba.isTxEnabled());
}

TEST_F(BridgeEdgePathsFixture,
       ByteBufferRejectsInvalidAppendAndHandlesEmptyReads) {
  ByteBuffer<4> buffer;
  const std::array<uint8_t, 5> bytes = {1U, 2U, 3U, 4U, 5U};

  EXPECT_FALSE(buffer.append(nullptr, 1U));
  EXPECT_FALSE(buffer.append(bytes.data(), bytes.size()));
  EXPECT_TRUE(buffer.append(bytes.data(), 4U));
  EXPECT_FALSE(buffer.append(bytes.data(), 1U));

  EXPECT_EQ(1, buffer.read_byte());
  EXPECT_EQ(2, buffer.peek_byte());
  EXPECT_EQ(3U, buffer.remaining());

  EXPECT_EQ(2, buffer.read_byte());
  EXPECT_EQ(3, buffer.read_byte());
  EXPECT_EQ(4, buffer.read_byte());
  EXPECT_EQ(-1, buffer.read_byte());
  EXPECT_EQ(-1, buffer.peek_byte());
  EXPECT_EQ(0U, buffer.remaining());
}

TEST_F(BridgeEdgePathsFixture, PlaintextRpcChannelBlockedWhenTxDisabled) {
  BiStream stream;
  reset_bridge_core(Bridge, stream, 0U, "");
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  Bridge.enterSafeState();
  EXPECT_FALSE(ba.isTxEnabled());
  stream.tx_buf.clear();

  const std::array<uint8_t, 4U> probe_packet = {0x01U, 0x02U, 0x03U, 0x04U};
  EXPECT_EQ(pw::Status::FailedPrecondition(),
            ba.invokeChannelSend(pw::as_bytes(pw::span(probe_packet))));
  EXPECT_EQ(0U, stream.tx_buf.len);

  reset_bridge_core(Bridge, stream, 0U, "");
  ba.onHandshakeTimeout();
  EXPECT_FALSE(ba.isTxEnabled());
  stream.tx_buf.clear();
  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("GetVersion"));
  EXPECT_EQ(0U, stream.tx_buf.len);
}

TEST_F(BridgeEdgePathsFixture, AbortedEncryptedHdlcWritePreservesNextFrame) {
  class FailingStream : public BiStream {
   public:
    size_t limit_bytes = 0U;
    size_t written_since_reset = 0U;
    size_t fail_attempts_remaining = 0U;

    size_t write(uint8_t b) override {
      if (fail_attempts_remaining > 0U && written_since_reset >= limit_bytes) {
        --fail_attempts_remaining;
        return 0U;
      }
      ++written_since_reset;
      return BiStream::write(b);
    }

    size_t write(const uint8_t* b, size_t s) override {
      size_t count = 0U;
      for (size_t i = 0U; i < s; ++i) {
        if (write(b[i]) == 0U) {
          break;
        }
        ++count;
      }
      return count;
    }
  };

  FailingStream stream;
  reset_bridge_core(Bridge, stream, 0U, "shared-key");
  auto& ba = TestAccessor::create(Bridge);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");
  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x31, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  ba.computeHandshakeTag(sync.nonce.bytes, sync.nonce.size, sync.tag.bytes);
  sync.tag.size = rpc::RPC_HANDSHAKE_TAG_LENGTH;
  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  ASSERT_TRUE(ba.isSessionKeysReady());
  stream.tx_buf.clear();
  ba.setTxAeadCounter(0U);

  // Fail once mid-ciphertext so FinishFrame() is skipped and the abort flag
  // write immediately afterwards still reaches the wire.
  stream.limit_bytes = 12U;
  stream.written_since_reset = 0U;
  stream.fail_attempts_remaining = 1U;
  const std::array<uint8_t, 8U> payload = {'A', 'B', 'C', 'D',
                                           'E', 'F', 'G', 'H'};
  EXPECT_FALSE(ba.invokeWriteEncryptedHdlcFrame(
      rpc::RPC_HDLC_ADDRESS_CONSOLE, pw::span<const uint8_t>(payload)));

  // Transmit a clean second encrypted frame; it must survive HDLC framing.
  stream.fail_attempts_remaining = 0U;
  EXPECT_TRUE(ba.invokeWriteEncryptedHdlcFrame(
      rpc::RPC_HDLC_ADDRESS_CONSOLE, pw::span<const uint8_t>(payload)));

  pw::hdlc::DecoderBuffer<1024> decoder;
  std::optional<pw::hdlc::Frame> frame;
  size_t cursor = 0U;
  size_t decoded_console_frames = 0U;
  while (extract_next_valid_hdlc_frame(stream.tx_buf, cursor, decoder, frame)) {
    if (!frame || frame->address() != rpc::RPC_HDLC_ADDRESS_CONSOLE) {
      continue;
    }
    ++decoded_console_frames;
    EXPECT_EQ(
        rpc::RPC_AEAD_COUNTER_SIZE + payload.size() + rpc::RPC_AEAD_TAG_SIZE,
        frame->data().size());
    const uint64_t counter =
        pw::bytes::ReadInOrder<uint64_t>(pw::endian::big, frame->data().data());
    EXPECT_EQ(2U, counter);
  }
  EXPECT_EQ(1U, decoded_console_frames);
}

TEST_F(BridgeEdgePathsFixture, InitFatalLatchBlocksLinkResetAndPlaintextSync) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  constexpr uint32_t kSysSvc = pw::tokenizer::Hash("rpc.pb.SystemService");

  // 1. POST failure latches fatal state and rejects HDLC + direct link ops.
  bridge::test::fault::enable(
      bridge::test::fault::FaultPoint::BRIDGE_FORCE_POST_FAIL);
  Bridge.begin(115200, "secret");
  bridge::test::fault::reset();
  auto& ba = TestAccessor::create(Bridge);
  EXPECT_FALSE(Bridge.isPostPassed());
  EXPECT_TRUE(ba.isFault());
  EXPECT_FALSE(ba.isTxEnabled());

  feed_rpc_request(ba, kSysSvc, pw::tokenizer::Hash("LinkReset"));
  EXPECT_TRUE(ba.isFault());
  EXPECT_FALSE(ba.isTxEnabled());

  Bridge._handleLinkReset();
  EXPECT_TRUE(ba.isFault());
  EXPECT_FALSE(ba.isTxEnabled());

  rpc_pb_LinkSync sync = rpc_pb_LinkSync_init_default;
  memset(sync.nonce.bytes, 0x55, rpc::RPC_HANDSHAKE_NONCE_LENGTH);
  sync.nonce.size = rpc::RPC_HANDSHAKE_NONCE_LENGTH;
  rpc_pb_LinkSync sync_resp = rpc_pb_LinkSync_init_default;
  Bridge._handleLinkSync(sync, sync_resp);
  EXPECT_FALSE(Bridge.isSynchronized());
  EXPECT_TRUE(ba.isFault());

  // 2. Overlong secret must not downgrade to plaintext LinkSync.
  std::array<char, 72> long_secret{};
  long_secret.fill('A');
  long_secret.back() = '\0';
  Bridge.begin(115200, long_secret.data());
  EXPECT_TRUE(ba.isFault());
  EXPECT_FALSE(ba.isTxEnabled());

  feed_rpc_request_msg(ba, kSysSvc, pw::tokenizer::Hash("LinkSync"),
                       rpc_pb_LinkSync_fields, sync);
  EXPECT_FALSE(Bridge.isSynchronized());
  EXPECT_TRUE(ba.isFault());
}

TEST_F(BridgeEdgePathsFixture,
       BaudrateBootloaderSubscriptionAndMailboxStatusValidation) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Zero baudrate returns InvalidArgument.
  rpc_pb_SetBaudratePacket zero_baud = rpc_pb_SetBaudratePacket_init_default;
  zero_baud.baudrate = 0U;
  EXPECT_EQ(pw::Status::InvalidArgument(),
            Bridge._handleSetBaudrate(zero_baud));

  // Invalid bootloader magic returns InvalidArgument; valid magic while
  // synchronized enters ENTERING_BOOTLOADER, and LinkReset cancels timer.
  rpc_pb_EnterBootloader bad_boot = rpc_pb_EnterBootloader_init_default;
  bad_boot.magic = 0U;
  EXPECT_EQ(pw::Status::InvalidArgument(),
            Bridge._handleEnterBootloader(bad_boot));

  rpc_pb_EnterBootloader good_boot = rpc_pb_EnterBootloader_init_default;
  good_boot.magic = rpc::RPC_BOOTLOADER_MAGIC;
  EXPECT_EQ(pw::OkStatus(), Bridge._handleEnterBootloader(good_boot));
  EXPECT_EQ(bridge::fsm::StateId::ENTERING_BOOTLOADER, ba.get_state_id());

  // Clear link session cancels pending bootloader timer cleanly.
  Bridge._handleLinkReset();
  EXPECT_FALSE(Bridge.isSynchronized());
  EXPECT_EQ(pw::Status::FailedPrecondition(),
            Bridge._handleEnterBootloader(good_boot));

  // Oversized PinSubscribe interval_ms or hysteresis is rejected.
  ba.setSynchronized();
  constexpr uint32_t kGpioSvc = pw::tokenizer::Hash("rpc.pb.GpioService");
  rpc_pb_PinSubscribeRequest bad_sub = rpc_pb_PinSubscribeRequest_init_default;
  bad_sub.pin = 13U;
  bad_sub.mode = rpc_pb_PinModeType_PIN_INPUT;
  bad_sub.interval_ms = static_cast<uint32_t>(UINT16_MAX) + 1U;
  bad_sub.hysteresis = 0U;
  bad_sub.enabled = true;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, bad_sub);
  EXPECT_EQ(-1, ba.subscriptionLastValueForPin(13U));

  bad_sub.interval_ms = 10U;
  bad_sub.hysteresis = static_cast<uint32_t>(UINT16_MAX) + 1U;
  feed_rpc_request_msg(ba, kGpioSvc, pw::tokenizer::Hash("SubscribePins"),
                       rpc_pb_PinSubscribeRequest_fields, bad_sub);
  EXPECT_EQ(-1, ba.subscriptionLastValueForPin(13U));

  // MailboxRpcService::Push returns ResourceExhausted when queue is full.
  Mailbox.onLost();
  constexpr uint32_t kMboxSvc = pw::tokenizer::Hash("rpc.pb.MailboxService");
  rpc_pb_MailboxPush push_msg = rpc_pb_MailboxPush_init_default;
  push_msg.data.bytes[0] = 0x42U;
  push_msg.data.size = 1U;
  for (size_t i = 0U; i < MAILBOX_QUEUE_CAPACITY + 1U; ++i) {
    feed_rpc_request_msg(ba, kMboxSvc, pw::tokenizer::Hash("Push"),
                         rpc_pb_MailboxPush_fields, push_msg);
  }
  EXPECT_FALSE(Mailbox._enqueue(
      pw::span<const uint8_t>(push_msg.data.bytes, push_msg.data.size)));
  Mailbox.onLost();
}
