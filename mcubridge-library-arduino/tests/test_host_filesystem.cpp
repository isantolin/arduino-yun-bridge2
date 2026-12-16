#define BRIDGE_ENABLE_TEST_INTERFACE 1

#include <string_view>
#include <errno.h>
#include <array>
#include <string>
#include <pw_transfer/internal/chunk.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>

#include "Bridge.h"
#include "BridgeTestInterface.h"
#include "hal/hal.h"
#include "pw_unit_test/framework.h"
#include "services/FileSystem.h"
#include "test_support.h"

// Global stubs for host environment
Stream* g_arduino_stream_delegate = nullptr;
HardwareSerial Serial;
HardwareSerial Serial1;
namespace {
using bridge::test::TestAccessor;

bool create_host_test_file(const char* name, pw::span<const uint8_t> data) {
  if (::mkdir("/tmp/mcubridge-host-fs", 0755) != 0 && errno != EEXIST) {
    return false;
  }
  std::string path("/tmp/mcubridge-host-fs/");
  path.append(name);
  FILE* f = fopen(path.c_str(), "wb");
  if (f == nullptr) return false;
  const size_t written = fwrite(data.data(), 1U, data.size(), f);
  fclose(f);
  return written == data.size();
}

TEST(HostFilesystem, HalRemoveFileRoundtrip) {
  const std::array<uint8_t, 8> payload = {'m', 'c', 'u', '-',
                                          'd', 'a', 't', 'a'};
  EXPECT_TRUE(create_host_test_file(
      "test_hal.bin", pw::span<const uint8_t>(payload.data(), payload.size())));
  EXPECT_TRUE(bridge::hal::removeFile("test_hal.bin").ok());
  EXPECT_FALSE(bridge::hal::removeFile("test_hal.bin").ok());
  EXPECT_TRUE(bridge::hal::removeFile("../escape.bin").IsInvalidArgument());
}

TEST(HostFilesystem, FilesystemApiRemove) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  FileSystem.remove("api_rem.bin");
  EXPECT_TRUE(Bridge.isSynchronized());
  EXPECT_TRUE(stream.tx_buf.len > 0);
}

TEST(HostFilesystem, FilesystemOnRemove) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  const std::array<uint8_t, 2> dummy = {1, 2};
  EXPECT_TRUE(create_host_test_file(
      "on_rem.bin", pw::span<const uint8_t>(dummy.data(), dummy.size())));
  rpc_pb_FileRemove msg = rpc_pb_FileRemove_init_default;
  bridge::pb::copy_string(msg.path, sizeof(msg.path), "on_rem.bin");
  FileSystem._onRemove(msg);
  EXPECT_FALSE(bridge::hal::removeFile("on_rem.bin").ok());
}

TEST(HostFilesystem, FilesystemApiRejectsWhenRpcTxIsUnavailable) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setTxEnabled(false);
  EXPECT_FALSE(Bridge.isRpcTxReady());

  FileSystem.remove("offline.bin");
  EXPECT_FALSE(Bridge.isRpcTxReady());
}

TEST(HostFilesystem, FilesystemApiEmptyAndErrorPaths) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // Empty remove
  FileSystem.remove("");
  EXPECT_TRUE(Bridge.isSynchronized());
}

pw::Status g_fs_last_status = pw::OkStatus();
size_t g_fs_status_count = 0;

void capture_fs_status(pw::Status code, pw::span<const uint8_t>) {
  g_fs_last_status = code;
  ++g_fs_status_count;
}

bool find_tx_packet(const BiStream& stream,
                    pw::rpc::internal::pwpb::PacketType type,
                    uint32_t service_id, uint32_t method_id,
                    pw::rpc::internal::Packet& out_packet,
                    std::array<uint8_t, 512>& payload_backing) {
  pw::hdlc::DecoderBuffer<1024> decoder;
  for (size_t i = 0; i < stream.tx_buf.len; ++i) {
    auto frame = decoder.Process(
        static_cast<pw::ByteSpan::element_type>(stream.tx_buf.data[i]));
    if (!frame.ok()) continue;
    auto pkt = pw::rpc::internal::Packet::FromBuffer(frame.value().data());
    if (!pkt.ok()) continue;
    if (pkt.value().type() != type || pkt.value().service_id() != service_id ||
        pkt.value().method_id() != method_id) {
      continue;
    }
    const auto p = pkt.value().payload();
    const size_t copy_len = std::min(p.size(), payload_backing.size());
    for (size_t j = 0; j < copy_len; ++j) {
      payload_backing[j] = static_cast<uint8_t>(p[j]);
    }
    out_packet = pw::rpc::internal::Packet(
        pkt.value().type(), pkt.value().channel_id(), pkt.value().service_id(),
        pkt.value().method_id(), pkt.value().call_id(),
        pw::as_bytes(pw::span<const uint8_t>(payload_backing.data(), copy_len)),
        pkt.value().status());
    return true;
  }
  return false;
}

void send_transfer_read_open(TestAccessor& ba, uint32_t call_id = 1U) {
  EXPECT_TRUE(send_hdlc_rpc(ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                            pw::tokenizer::Hash("Read"), {},
                            pw::rpc::internal::pwpb::PacketType::REQUEST,
                            call_id) > 0);
}

void send_transfer_read_chunk(TestAccessor& ba, uint32_t resource_id,
                              pw::transfer::internal::Chunk::Type type,
                              uint32_t call_id = 1U) {
  pw::transfer::internal::Chunk chunk(pw::transfer::ProtocolVersion::kLegacy,
                                      type);
  chunk.set_session_id(resource_id)
      .set_window_end_offset(64U)
      .set_max_chunk_size_bytes(32U);
  if (type != pw::transfer::internal::Chunk::Type::kStart) {
    chunk.set_offset(4U);
  }
  std::array<pw::ByteSpan::element_type, 64> encoded_buf{};
  auto encoded =
      chunk.Encode(pw::ByteSpan(encoded_buf.data(), encoded_buf.size()));
  if (!encoded.ok()) {
    ADD_FAILURE() << "Failed to encode pw_transfer test chunk";
    return;
  }
  EXPECT_TRUE(send_hdlc_rpc(
                  ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                  pw::tokenizer::Hash("Read"),
                  pw::span<const uint8_t>(
                      reinterpret_cast<const uint8_t*>(encoded.value().data()),
                      encoded.value().size()),
                  pw::rpc::internal::pwpb::PacketType::CLIENT_STREAM,
                  call_id) > 0);
}

void send_transfer_read_start_chunk(TestAccessor& ba, uint32_t resource_id,
                                    uint32_t call_id = 1U) {
  send_transfer_read_chunk(
      ba, resource_id, pw::transfer::internal::Chunk::Type::kStart, call_id);
}

TEST(HostFilesystem, FilesystemUploadValidationAndUnavailable) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  const std::array<uint8_t, 4> payload = {'t', 'e', 's', 't'};
  EXPECT_FALSE(FileSystem.uploadPending());

  // Empty path and empty data are rejected without starting an upload.
  EXPECT_FALSE(FileSystem.upload(
      "", pw::span<const uint8_t>(payload.data(), payload.size())));
  EXPECT_FALSE(FileSystem.upload("valid.bin", pw::span<const uint8_t>()));

  // Path equal to or longer than the protobuf char buffer (leaving no NUL).
  std::array<char, sizeof(rpc_pb_FileUpload{}.path)> long_path{};
  long_path.fill('a');
  EXPECT_FALSE(FileSystem.upload(
      std::string_view(long_path.data(), long_path.size()),
      pw::span<const uint8_t>(payload.data(), payload.size())));

  // Oversized buffer (> UINT32_MAX) on 64-bit hosts is rejected before access.
  if constexpr (sizeof(size_t) > sizeof(uint32_t)) {
    const pw::span<const uint8_t> huge_span(
        payload.data(), static_cast<size_t>(UINT32_MAX) + 1U);
    EXPECT_FALSE(FileSystem.upload("huge.bin", huge_span));
  }

  // Unavailable RPC TX emits UNAVAILABLE and returns false.
  g_fs_last_status = pw::OkStatus();
  g_fs_status_count = 0;
  Bridge.onStatus(BridgeClass::StatusHandler(&capture_fs_status));
  ba.setTxEnabled(false);
  EXPECT_FALSE(FileSystem.upload(
      "offline.bin", pw::span<const uint8_t>(payload.data(), payload.size())));
  EXPECT_EQ(1U, g_fs_status_count);
  EXPECT_EQ(static_cast<int>(pw::Status::Unavailable().code()),
            static_cast<int>(g_fs_last_status.code()));
  EXPECT_FALSE(FileSystem.uploadPending());
  Bridge.onStatus(BridgeClass::StatusHandler());
}

TEST(HostFilesystem, FilesystemUploadTransferReadArmedAndDisarmed) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  // 1. Disarmed PrepareRead: daemon requests FILE_UPLOAD_RESOURCE_ID before
  // any sketch upload is armed -> handler returns FAILED_PRECONDITION.
  send_transfer_read_open(ba, 10U);
  stream.tx_buf.clear();
  send_transfer_read_start_chunk(ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID, 10U);
  Bridge.process();

  pw::rpc::internal::Packet chunk_pkt;
  std::array<uint8_t, 512> chunk_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::SERVER_STREAM,
                     pw::tokenizer::Hash("pw.transfer.Transfer"),
                     pw::tokenizer::Hash("Read"), chunk_pkt, chunk_payload));
  auto parsed_err = pw::transfer::internal::Chunk::Parse(chunk_pkt.payload());
  ASSERT_TRUE(parsed_err.ok());
  ASSERT_TRUE(parsed_err.value().status().has_value());
  // Upstream pw_transfer maps non-permission/non-unimplemented PrepareRead()
  // failures (FailedPrecondition from disarmed UploadTransferHandler) to
  // DATA_LOSS on the wire.
  EXPECT_EQ(static_cast<int>(pw::Status::DataLoss().code()),
            static_cast<int>(parsed_err.value().status().value().code()));

  // 2. Armed upload + concurrent rejection + real pw_transfer read + OK finish.
  const std::array<uint8_t, 10> upload_data = {'m', 'c', 'u', '-', 'u',
                                               'p', 'l', 'o', 'a', 'd'};
  stream.tx_buf.clear();
  EXPECT_TRUE(FileSystem.upload(
      "logs/telemetry.bin",
      pw::span<const uint8_t>(upload_data.data(), upload_data.size())));
  EXPECT_TRUE(FileSystem.uploadPending());

  // Concurrent upload must be rejected while one is in progress.
  EXPECT_FALSE(FileSystem.upload(
      "logs/second.bin",
      pw::span<const uint8_t>(upload_data.data(), upload_data.size())));

  // Verify the outgoing FileSystemService.Upload RPC request payload.
  pw::rpc::internal::Packet upload_req;
  std::array<uint8_t, 512> upload_req_payload{};
  EXPECT_TRUE(find_tx_packet(
      stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.FileSystemService"),
      pw::tokenizer::Hash("Upload"), upload_req, upload_req_payload));
  rpc_pb_FileUpload decoded_req = rpc_pb_FileUpload_init_default;
  pb_istream_t istream = pb_istream_from_buffer(
      reinterpret_cast<const uint8_t*>(upload_req.payload().data()),
      upload_req.payload().size());
  EXPECT_TRUE(pb_decode(&istream, rpc_pb_FileUpload_fields, &decoded_req));
  EXPECT_STREQ("logs/telemetry.bin", decoded_req.path);
  EXPECT_EQ(upload_data.size(), decoded_req.size);

  // Trigger pw_transfer read against the armed UploadTransferHandler.
  stream.tx_buf.clear();
  send_transfer_read_start_chunk(ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID, 10U);
  Bridge.process();

  pw::rpc::internal::Packet data_pkt;
  std::array<uint8_t, 512> data_pkt_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::SERVER_STREAM,
                     pw::tokenizer::Hash("pw.transfer.Transfer"),
                     pw::tokenizer::Hash("Read"), data_pkt, data_pkt_payload));
  auto parsed_data = pw::transfer::internal::Chunk::Parse(data_pkt.payload());
  ASSERT_TRUE(parsed_data.ok());
  ASSERT_EQ(upload_data.size(), parsed_data.value().payload().size());
  EXPECT_EQ(0, memcmp(upload_data.data(), parsed_data.value().payload().data(),
                      upload_data.size()));

  // Complete the Upload RPC with OK -> disarms handler and clears pending.
  ba.invokeRpcResponse(
      pw::rpc::internal::Packet::Response(upload_req, pw::OkStatus()));
  EXPECT_FALSE(FileSystem.uploadPending());
  EXPECT_TRUE(FileSystem.lastUploadStatus().ok());

  // A late retransmit chunk on the still-open pw_transfer session after
  // disarm() must never invoke pure-virtual Stream::DoSeek/DoRead on a
  // destroyed MemoryReader; the empty live reader rejects the seek cleanly.
  stream.tx_buf.clear();
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersRetransmit, 10U);
  Bridge.process();
  pw::rpc::internal::Packet late_pkt;
  std::array<uint8_t, 512> late_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::SERVER_STREAM,
                     pw::tokenizer::Hash("pw.transfer.Transfer"),
                     pw::tokenizer::Hash("Read"), late_pkt, late_payload));
  auto parsed_late = pw::transfer::internal::Chunk::Parse(late_pkt.payload());
  ASSERT_TRUE(parsed_late.ok());
  ASSERT_TRUE(parsed_late.value().status().has_value());
  EXPECT_FALSE(parsed_late.value().status().value().ok());
}

TEST(HostFilesystem, FilesystemUploadErrorResetAndUnimplementedServerRpc) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  const std::array<uint8_t, 4> payload = {0xAAU, 0xBBU, 0xCCU, 0xDDU};
  stream.tx_buf.clear();
  EXPECT_TRUE(FileSystem.upload(
      "err.bin", pw::span<const uint8_t>(payload.data(), payload.size())));
  EXPECT_TRUE(FileSystem.uploadPending());

  pw::rpc::internal::Packet upload_req;
  std::array<uint8_t, 512> upload_req_payload{};
  EXPECT_TRUE(find_tx_packet(
      stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.FileSystemService"),
      pw::tokenizer::Hash("Upload"), upload_req, upload_req_payload));

  // Deliver a SERVER_ERROR -> invokes on_error -> updates lastUploadStatus.
  ba.invokeRpcResponse(pw::rpc::internal::Packet::ServerError(
      upload_req, pw::Status::PermissionDenied()));
  EXPECT_FALSE(FileSystem.uploadPending());
  EXPECT_EQ(static_cast<int>(pw::Status::PermissionDenied().code()),
            static_cast<int>(FileSystem.lastUploadStatus().code()));

  // Start another upload and clear it with _resetUpload().
  EXPECT_TRUE(FileSystem.upload(
      "reset.bin", pw::span<const uint8_t>(payload.data(), payload.size())));
  EXPECT_TRUE(FileSystem.uploadPending());
  FileSystem._resetUpload();
  EXPECT_FALSE(FileSystem.uploadPending());
  EXPECT_EQ(static_cast<int>(pw::Status::Aborted().code()),
            static_cast<int>(FileSystem.lastUploadStatus().code()));

  // MCU server rejects inbound FileSystemService.Upload with UNIMPLEMENTED.
  stream.tx_buf.clear();
  rpc_pb_FileUpload inbound = rpc_pb_FileUpload_init_default;
  bridge::pb::copy_string(inbound.path, sizeof(inbound.path), "nope.bin");
  inbound.size = 4U;
  EXPECT_TRUE(send_rpc_request(ba,
                               pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                               pw::tokenizer::Hash("Upload"),
                               rpc_pb_FileUpload_fields, inbound, 77U) > 0);
  pw::rpc::internal::Packet resp_pkt;
  std::array<uint8_t, 512> resp_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::RESPONSE,
                     pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                     pw::tokenizer::Hash("Upload"), resp_pkt, resp_payload));
  EXPECT_EQ(static_cast<int>(pw::Status::Unimplemented().code()),
            static_cast<int>(resp_pkt.status().code()));
  // MCU server rejects retired FileSystemService.Write with NOT_FOUND.
  stream.tx_buf.clear();
  EXPECT_TRUE(send_hdlc_rpc(ba, pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                            pw::tokenizer::Hash("Write"), {},
                            pw::rpc::internal::pwpb::PacketType::REQUEST,
                            78U) > 0);
  pw::rpc::internal::Packet err_pkt;
  std::array<uint8_t, 512> err_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::SERVER_ERROR,
                     pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                     pw::tokenizer::Hash("Write"), err_pkt, err_payload));
  EXPECT_EQ(static_cast<int>(pw::Status::NotFound().code()),
            static_cast<int>(err_pkt.status().code()));
}

TEST(HostFilesystem, TransferHandlerAndBridgeLifecycleRegression) {
  BiStream stream;
  // Repeated reset_bridge_core cycles must cleanly detach and re-attach
  // g_upload_handler and static RPC services without intrusive-list crashes.
  for (int i = 0; i < 3; ++i) {
    stream.clear();
    reset_bridge_core(Bridge, stream);
  }

  // Stack-allocated BridgeClass constructed, registered (taking ownership from
  // global Bridge), processed, and destroyed cleanly at scope exit.
  {
    BiStream local_stream;
    BridgeClass local_bridge(local_stream);
    local_bridge.begin(0, "");
    local_bridge.process();
    // Re-calling begin() on the same instance must be idempotent.
    local_bridge.begin(0, "");
  }

  // Global Bridge can be re-initialized and handle cooperative pw_transfer
  // queue overflow cleanly in BridgeClass::process().
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  send_transfer_read_open(ba, 20U);

  g_fs_last_status = pw::OkStatus();
  g_fs_status_count = 0;
  Bridge.onStatus(BridgeClass::StatusHandler(&capture_fs_status));
  // Enqueue 3 non-initial chunks without polling -> overflows the 2-slot
  // cooperative event queue (ProcessServerChunk enqueues directly).
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersContinue, 20U);
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersContinue, 20U);
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersContinue, 20U);
  Bridge.process();
  EXPECT_TRUE(g_fs_status_count >= 1U);
  EXPECT_EQ(static_cast<int>(pw::Status::ResourceExhausted().code()),
            static_cast<int>(g_fs_last_status.code()));
  Bridge.onStatus(BridgeClass::StatusHandler());

  // Destroying Bridge while events are queued must still detach cleanly.
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersContinue, 20U);
  send_transfer_read_chunk(
      ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kParametersContinue, 20U);
  reset_bridge_core(Bridge, stream);
}

TEST(HostFilesystem, SystemServiceXoffXonRpcHandlers) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  rpc_pb_SubscribeRequest req = rpc_pb_SubscribeRequest_init_default;
  stream.tx_buf.clear();
  EXPECT_TRUE(send_rpc_request(ba, pw::tokenizer::Hash("rpc.pb.SystemService"),
                               pw::tokenizer::Hash("Xoff"),
                               rpc_pb_SubscribeRequest_fields, req, 31U) > 0);
  pw::rpc::internal::Packet xoff_resp;
  std::array<uint8_t, 512> resp_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::RESPONSE,
                     pw::tokenizer::Hash("rpc.pb.SystemService"),
                     pw::tokenizer::Hash("Xoff"), xoff_resp, resp_payload));
  EXPECT_TRUE(xoff_resp.status().ok());

  stream.tx_buf.clear();
  EXPECT_TRUE(send_rpc_request(ba, pw::tokenizer::Hash("rpc.pb.SystemService"),
                               pw::tokenizer::Hash("Xon"),
                               rpc_pb_SubscribeRequest_fields, req, 32U) > 0);
  pw::rpc::internal::Packet xon_resp;
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::RESPONSE,
                     pw::tokenizer::Hash("rpc.pb.SystemService"),
                     pw::tokenizer::Hash("Xon"), xon_resp, resp_payload));
  EXPECT_TRUE(xon_resp.status().ok());
}

TEST(HostFilesystem, FilesystemUploadTransferCompletionAndAbort) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  const std::array<uint8_t, 6> payload = {'o', 'k', '-', 'd', 'a', 't'};

  // 1. Complete a pw_transfer server read with OkStatus() after elapsed_ms > 0.
  stream.tx_buf.clear();
  EXPECT_TRUE(FileSystem.upload(
      "logs/ok.bin",
      pw::span<const uint8_t>(payload.data(), payload.size())));
  pw::rpc::internal::Packet upload_req;
  std::array<uint8_t, 512> upload_req_payload{};
  EXPECT_TRUE(find_tx_packet(
      stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.FileSystemService"),
      pw::tokenizer::Hash("Upload"), upload_req, upload_req_payload));

  send_transfer_read_open(ba, 40U);
  send_transfer_read_start_chunk(ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID, 40U);
  Bridge.process();
  ::delay(5U);
  {
    pw::transfer::internal::Chunk done(
        pw::transfer::ProtocolVersion::kLegacy,
        pw::transfer::internal::Chunk::Type::kCompletion);
    done.set_session_id(rpc::RPC_FILE_UPLOAD_RESOURCE_ID)
        .set_status(pw::OkStatus());
    std::array<pw::ByteSpan::element_type, 64> buf{};
    auto enc = done.Encode(pw::ByteSpan(buf.data(), buf.size()));
    ASSERT_TRUE(enc.ok());
    EXPECT_TRUE(send_hdlc_rpc(
                    ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                    pw::tokenizer::Hash("Read"),
                    pw::span<const uint8_t>(
                        reinterpret_cast<const uint8_t*>(enc.value().data()),
                        enc.value().size()),
                    pw::rpc::internal::pwpb::PacketType::CLIENT_STREAM,
                    40U) > 0);
  }
  Bridge.process();
  ba.invokeRpcResponse(
      pw::rpc::internal::Packet::Response(upload_req, pw::OkStatus()));
  EXPECT_FALSE(FileSystem.uploadPending());

  // 2. Complete a pw_transfer server read with Aborted() and Cancelled().
  const pw::Status abort_statuses[] = {pw::Status::Aborted(),
                                       pw::Status::Cancelled()};
  for (size_t idx = 0; idx < 2U; ++idx) {
    const uint32_t call_id = static_cast<uint32_t>(41U + idx);
    stream.tx_buf.clear();
    EXPECT_TRUE(FileSystem.upload(
        "logs/abort.bin",
        pw::span<const uint8_t>(payload.data(), payload.size())));
    EXPECT_TRUE(find_tx_packet(
        stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
        pw::tokenizer::Hash("rpc.pb.FileSystemService"),
        pw::tokenizer::Hash("Upload"), upload_req, upload_req_payload));

    send_transfer_read_open(ba, call_id);
    send_transfer_read_start_chunk(ba, rpc::RPC_FILE_UPLOAD_RESOURCE_ID,
                                   call_id);
    Bridge.process();
    ::delay(2U);

    pw::transfer::internal::Chunk abort_chunk(
        pw::transfer::ProtocolVersion::kLegacy,
        pw::transfer::internal::Chunk::Type::kCompletion);
    abort_chunk.set_session_id(rpc::RPC_FILE_UPLOAD_RESOURCE_ID)
        .set_status(abort_statuses[idx]);
    std::array<pw::ByteSpan::element_type, 64> buf{};
    auto enc = abort_chunk.Encode(pw::ByteSpan(buf.data(), buf.size()));
    ASSERT_TRUE(enc.ok());
    EXPECT_TRUE(send_hdlc_rpc(
                    ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                    pw::tokenizer::Hash("Read"),
                    pw::span<const uint8_t>(
                        reinterpret_cast<const uint8_t*>(enc.value().data()),
                        enc.value().size()),
                    pw::rpc::internal::pwpb::PacketType::CLIENT_STREAM,
                    call_id) > 0);
    Bridge.process();
    ba.invokeRpcResponse(
        pw::rpc::internal::Packet::Response(upload_req, pw::OkStatus()));
    EXPECT_FALSE(FileSystem.uploadPending());
  }
}

void send_transfer_write_open(TestAccessor& ba, uint32_t call_id = 50U) {
  EXPECT_TRUE(send_hdlc_rpc(ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                            pw::tokenizer::Hash("Write"), {},
                            pw::rpc::internal::pwpb::PacketType::REQUEST,
                            call_id) > 0);
}

void send_transfer_write_chunk(TestAccessor& ba, uint32_t resource_id,
                               pw::transfer::internal::Chunk::Type type,
                               pw::ConstByteSpan payload = {},
                               uint32_t call_id = 50U) {
  pw::transfer::internal::Chunk chunk(pw::transfer::ProtocolVersion::kLegacy,
                                      type);
  chunk.set_session_id(resource_id);
  if (type == pw::transfer::internal::Chunk::Type::kData) {
    chunk.set_offset(0U).set_remaining_bytes(0U).set_payload(payload);
  }
  std::array<pw::ByteSpan::element_type, 128> encoded_buf{};
  auto encoded =
      chunk.Encode(pw::ByteSpan(encoded_buf.data(), encoded_buf.size()));
  if (!encoded.ok()) {
    ADD_FAILURE() << "Failed to encode pw_transfer write test chunk";
    return;
  }
  EXPECT_TRUE(send_hdlc_rpc(
                  ba, pw::tokenizer::Hash("pw.transfer.Transfer"),
                  pw::tokenizer::Hash("Write"),
                  pw::span<const uint8_t>(
                      reinterpret_cast<const uint8_t*>(encoded.value().data()),
                      encoded.value().size()),
                  pw::rpc::internal::pwpb::PacketType::CLIENT_STREAM,
                  call_id) > 0);
}

TEST(HostFilesystem, FilesystemDownloadValidationAndTransferWrite) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  std::array<uint8_t, 16> dest{};
  EXPECT_FALSE(FileSystem.downloadPending());
  EXPECT_FALSE(
      FileSystem.download("", pw::span<uint8_t>(dest.data(), dest.size())));
  EXPECT_FALSE(FileSystem.download("valid.bin", pw::span<uint8_t>()));

  std::array<char, sizeof(rpc_pb_FileDownload{}.path)> long_path{};
  long_path.fill('b');
  EXPECT_FALSE(FileSystem.download(
      std::string_view(long_path.data(), long_path.size()),
      pw::span<uint8_t>(dest.data(), dest.size())));

  ba.setTxEnabled(false);
  EXPECT_FALSE(FileSystem.download(
      "offline.bin", pw::span<uint8_t>(dest.data(), dest.size())));
  EXPECT_FALSE(FileSystem.downloadPending());
  ba.setTxEnabled(true);

  send_transfer_write_open(ba, 50U);
  stream.tx_buf.clear();
  send_transfer_write_chunk(ba, rpc::RPC_FILE_DOWNLOAD_RESOURCE_ID,
                            pw::transfer::internal::Chunk::Type::kStart, {},
                            50U);
  Bridge.process();
  pw::rpc::internal::Packet err_pkt;
  std::array<uint8_t, 512> err_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::SERVER_STREAM,
                     pw::tokenizer::Hash("pw.transfer.Transfer"),
                     pw::tokenizer::Hash("Write"), err_pkt, err_payload));
  auto parsed_err = pw::transfer::internal::Chunk::Parse(err_pkt.payload());
  ASSERT_TRUE(parsed_err.ok());
  ASSERT_TRUE(parsed_err.value().status().has_value());
  EXPECT_FALSE(parsed_err.value().status().value().ok());

  stream.tx_buf.clear();
  EXPECT_TRUE(FileSystem.download(
      "cfg/board.bin", pw::span<uint8_t>(dest.data(), dest.size())));
  EXPECT_TRUE(FileSystem.downloadPending());
  EXPECT_FALSE(FileSystem.download(
      "cfg/second.bin", pw::span<uint8_t>(dest.data(), dest.size())));

  pw::rpc::internal::Packet dl_req;
  std::array<uint8_t, 512> dl_req_payload{};
  EXPECT_TRUE(find_tx_packet(
      stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.FileSystemService"),
      pw::tokenizer::Hash("Download"), dl_req, dl_req_payload));

  send_transfer_write_open(ba, 51U);
  stream.tx_buf.clear();
  send_transfer_write_chunk(ba, rpc::RPC_FILE_DOWNLOAD_RESOURCE_ID,
                            pw::transfer::internal::Chunk::Type::kStart, {},
                            51U);
  Bridge.process();

  const std::array<uint8_t, 5> rx_bytes = {'h', 'e', 'l', 'l', 'o'};
  stream.tx_buf.clear();
  send_transfer_write_chunk(
      ba, rpc::RPC_FILE_DOWNLOAD_RESOURCE_ID,
      pw::transfer::internal::Chunk::Type::kData,
      pw::as_bytes(pw::span<const uint8_t>(rx_bytes.data(), rx_bytes.size())),
      51U);
  Bridge.process();

  ba.invokeRpcResponse(
      pw::rpc::internal::Packet::Response(dl_req, pw::OkStatus()));
  EXPECT_FALSE(FileSystem.downloadPending());
  EXPECT_TRUE(FileSystem.lastDownloadStatus().ok());
  EXPECT_EQ(rx_bytes.size(), FileSystem.lastDownloadSize());
  EXPECT_EQ(0, memcmp(rx_bytes.data(), dest.data(), rx_bytes.size()));

  stream.tx_buf.clear();
  EXPECT_TRUE(FileSystem.download(
      "cfg/err.bin", pw::span<uint8_t>(dest.data(), dest.size())));
  pw::rpc::internal::Packet dl_err_req;
  std::array<uint8_t, 512> dl_err_payload{};
  EXPECT_TRUE(find_tx_packet(
      stream, pw::rpc::internal::pwpb::PacketType::REQUEST,
      pw::tokenizer::Hash("rpc.pb.FileSystemService"),
      pw::tokenizer::Hash("Download"), dl_err_req, dl_err_payload));
  ba.invokeRpcResponse(pw::rpc::internal::Packet::ServerError(
      dl_err_req, pw::Status::PermissionDenied()));
  EXPECT_FALSE(FileSystem.downloadPending());
  EXPECT_EQ(static_cast<int>(pw::Status::PermissionDenied().code()),
            static_cast<int>(FileSystem.lastDownloadStatus().code()));
  EXPECT_EQ(0U, FileSystem.lastDownloadSize());

  EXPECT_TRUE(FileSystem.download(
      "cfg/abort.bin", pw::span<uint8_t>(dest.data(), dest.size())));
  EXPECT_TRUE(FileSystem.downloadPending());
  FileSystem._resetDownload();
  EXPECT_FALSE(FileSystem.downloadPending());
  EXPECT_EQ(static_cast<int>(pw::Status::Aborted().code()),
            static_cast<int>(FileSystem.lastDownloadStatus().code()));
  EXPECT_EQ(0U, FileSystem.lastDownloadSize());

  stream.tx_buf.clear();
  rpc_pb_FileDownload inbound = rpc_pb_FileDownload_init_default;
  bridge::pb::copy_string(inbound.path, sizeof(inbound.path), "nope.bin");
  EXPECT_TRUE(send_rpc_request(ba,
                               pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                               pw::tokenizer::Hash("Download"),
                               rpc_pb_FileDownload_fields, inbound, 79U) > 0);
  pw::rpc::internal::Packet resp_pkt;
  std::array<uint8_t, 512> resp_payload{};
  EXPECT_TRUE(
      find_tx_packet(stream, pw::rpc::internal::pwpb::PacketType::RESPONSE,
                     pw::tokenizer::Hash("rpc.pb.FileSystemService"),
                     pw::tokenizer::Hash("Download"), resp_pkt, resp_payload));
  EXPECT_EQ(static_cast<int>(pw::Status::Unimplemented().code()),
            static_cast<int>(resp_pkt.status().code()));
}

}  // namespace
