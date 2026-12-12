#define BRIDGE_ENABLE_TEST_INTERFACE 1

#include <array>
#include <pw_stream/memory_stream.h>

#include "Bridge.h"
#include "BridgeTestInterface.h"
#include "pw_unit_test/framework.h"
#include "services/Console.h"
#include "services/DataStore.h"
#include "services/FileSystem.h"
#include "services/Mailbox.h"
#include "services/Process.h"
#include "test_support.h"

// Bridge and core services are already provided by production code.
HardwareSerial Serial;
HardwareSerial Serial1;
Stream* g_arduino_stream_delegate = nullptr;

namespace {

static BiStream g_test_stream;

TEST(Integrated, BridgeCore) {
  g_test_stream.clear();
  reset_bridge_core(Bridge, g_test_stream, 0, "top-secret");
  auto& accessor = bridge::test::TestAccessor::create(Bridge);

  rpc_pb_LinkSync sync_req = rpc_pb_LinkSync_init_default;
  memset(sync_req.nonce.bytes, 1, 16);
  sync_req.nonce.size = 16;
  accessor.computeHandshakeTag(sync_req.nonce.bytes, 16, sync_req.tag.bytes);
  sync_req.tag.size = 16;

  uint8_t payload_buf[64];
  pb_ostream_t ostream =
      pb_ostream_from_buffer(payload_buf, sizeof(payload_buf));
  EXPECT_TRUE(pb_encode(&ostream, rpc_pb_LinkSync_fields, &sync_req));

  std::array<uint8_t, 256> frame_buf;
  size_t frame_len = build_hdlc_rpc_frame(
      1, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.SystemService"),
      pw::tokenizer::Hash("LinkSync"),
      pw::span<const uint8_t>(payload_buf, ostream.bytes_written), frame_buf, 1,
      1);
  EXPECT_TRUE(frame_len > 0);

  accessor.feedHdlcBytes(pw::span<const uint8_t>(frame_buf.data(), frame_len));
  EXPECT_TRUE(Bridge.isSynchronized());
}

TEST(Integrated, TransferClientReadStartsAndCancelsOnSharedThread) {
  g_test_stream.clear();
  reset_bridge_core(Bridge, g_test_stream, 0, "");
  auto& accessor = bridge::test::TestAccessor::create(Bridge);
  accessor.setSynchronized();

  std::array<pw::ByteSpan::element_type, 32> output_bytes{};
  pw::stream::MemoryWriter output(
      pw::ByteSpan(output_bytes.data(), output_bytes.size()));
  bool completion_called = false;
  pw::Status completion_status = pw::Status::Internal();

  // Gateway resource 1 is its in-memory transfer buffer. The fake host stream
  // has no remote peer, so cancel after the initial request is polled. This
  // exercises the real Client::Read lifecycle without adding a thread or
  // leaving a retry running after the test.
  auto transfer = Bridge.transferClient().Read(
      1U, output, [&completion_called, &completion_status](pw::Status status) {
        completion_status = status;
        completion_called = true;
      });
  ASSERT_TRUE(transfer.ok());

  Bridge.process();
  EXPECT_GT(g_test_stream.tx_buf.len, 0U);
  transfer.value().Cancel();
  for (size_t poll = 0; poll < 4U && !completion_called; ++poll) {
    Bridge.process();
  }

  EXPECT_TRUE(completion_called);
  EXPECT_EQ(completion_status, pw::Status::Cancelled());

  // A cancelled client operation must release the shared transfer thread so
  // the next sequential read can start and be cancelled independently.
  g_test_stream.tx_buf.clear();
  std::array<pw::ByteSpan::element_type, 32> second_output_bytes{};
  pw::stream::MemoryWriter second_output(
      pw::ByteSpan(second_output_bytes.data(), second_output_bytes.size()));
  bool second_completion_called = false;
  pw::Status second_completion_status = pw::Status::Internal();
  auto second_transfer = Bridge.transferClient().Read(
      1U, second_output,
      [&second_completion_called, &second_completion_status](
          pw::Status status) {
        second_completion_status = status;
        second_completion_called = true;
      });
  ASSERT_TRUE(second_transfer.ok());

  Bridge.process();
  EXPECT_GT(g_test_stream.tx_buf.len, 0U);
  second_transfer.value().Cancel();
  for (size_t poll = 0; poll < 4U && !second_completion_called; ++poll) {
    Bridge.process();
  }

  EXPECT_TRUE(second_completion_called);
  EXPECT_EQ(second_completion_status, pw::Status::Cancelled());
}

TEST(Integrated, Components) {
  g_test_stream.clear();
  reset_bridge_core(Bridge, g_test_stream, 0, "");
  auto& ba = bridge::test::TestAccessor::create(Bridge);
  ba.setSynchronized();

  Console.begin();
  Console.write('H');
  Console.process();
  EXPECT_TRUE(g_test_stream.tx_buf.len > 0);

  FileSystem.remove("test.txt");

#if BRIDGE_ENABLE_DATASTORE
  std::array<uint8_t, 1> val = {1};
  DataStore.set("k", pw::span<const uint8_t>(val.data(), 1));
#endif

#if BRIDGE_ENABLE_MAILBOX
  EXPECT_TRUE(Mailbox.requestRead());
#endif

  Process.kill(123);
}

}  // namespace
