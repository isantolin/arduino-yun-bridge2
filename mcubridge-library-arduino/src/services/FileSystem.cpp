
#include "services/FileSystem.h"

#include <pw_span/span.h>

#include <string_view>

#include "Bridge.h"

#if BRIDGE_ENABLE_FILESYSTEM

#include <pw_stream/memory_stream.h>
#include <pw_transfer/cooperative_handler_registration.h>
#include <pw_transfer/handler.h>

#include <optional>

#include "protocol/rpc_protocol.h"

namespace {

bool g_upload_handler_destroyed = false;
bool g_download_handler_destroyed = false;

// Read-only view over the sketch buffer of the upload in progress. The
// daemon may retry reads; the resource stays armed until the Upload call
// completes.
class UploadTransferHandler final : public pw::transfer::ReadOnlyHandler {
 public:
  UploadTransferHandler()
      : pw::transfer::ReadOnlyHandler(rpc::RPC_FILE_UPLOAD_RESOURCE_ID) {
    reader_.emplace(pw::ConstByteSpan());
    set_reader(*reader_);
  }

  ~UploadTransferHandler() override {
    registration_.Detach(*this);
    g_upload_handler_destroyed = true;
  }

  bool attach(pw::transfer::TransferService& service,
              pw::transfer::TransferThread& thread) {
    return registration_.Attach(*this, service, thread);
  }

  bool detachFrom(const pw::transfer::TransferService& service) {
    return registration_.DetachFrom(*this, service);
  }

  void arm(pw::ConstByteSpan data) { data_ = data; }

  void disarm() {
    data_ = pw::ConstByteSpan();
    // Keep a live empty MemoryReader in-place so an in-flight pw::transfer
    // ServerContext cannot invoke pure-virtual Stream::DoSeek/DoRead if a
    // retry timeout fires before the session closes.
    reader_.emplace(pw::ConstByteSpan());
  }

  pw::Status PrepareRead() override {
    if (data_.empty()) return pw::Status::FailedPrecondition();
    reader_.emplace(data_);
    set_reader(*reader_);
    return pw::OkStatus();
  }

 private:
  pw::transfer::CooperativeHandlerRegistration registration_;
  pw::ConstByteSpan data_;
  std::optional<pw::stream::MemoryReader> reader_;
};

class DownloadTransferHandler final : public pw::transfer::WriteOnlyHandler {
 public:
  DownloadTransferHandler()
      : pw::transfer::WriteOnlyHandler(rpc::RPC_FILE_DOWNLOAD_RESOURCE_ID) {
    writer_.emplace(pw::ByteSpan());
    set_writer(*writer_);
  }

  ~DownloadTransferHandler() override {
    registration_.Detach(*this);
    g_download_handler_destroyed = true;
  }

  bool attach(pw::transfer::TransferService& service,
              pw::transfer::TransferThread& thread) {
    return registration_.Attach(*this, service, thread);
  }

  bool detachFrom(const pw::transfer::TransferService& service) {
    return registration_.DetachFrom(*this, service);
  }

  void arm(pw::ByteSpan dest) {
    dest_ = dest;
    written_bytes_ = 0U;
  }

  void disarm() {
    dest_ = pw::ByteSpan();
    writer_.emplace(pw::ByteSpan());
  }

  size_t writtenBytes() const { return written_bytes_; }

  pw::Status PrepareWrite() override {
    if (dest_.empty()) return pw::Status::FailedPrecondition();
    written_bytes_ = 0U;
    writer_.emplace(dest_);
    set_writer(*writer_);
    return pw::OkStatus();
  }

  pw::Status FinalizeWrite(pw::Status status) override {
    if (status.ok() && writer_.has_value()) {
      written_bytes_ = writer_->bytes_written();
    }
    return status;
  }

 private:
  pw::transfer::CooperativeHandlerRegistration registration_;
  pw::ByteSpan dest_;
  size_t written_bytes_ = 0U;
  std::optional<pw::stream::MemoryWriter> writer_;
};

UploadTransferHandler g_upload_handler;
pw::rpc::NanopbUnaryReceiver<rpc_pb_Empty> g_upload_call;
bool g_upload_pending = false;
pw::Status g_last_upload_status;

DownloadTransferHandler g_download_handler;
pw::rpc::NanopbUnaryReceiver<rpc_pb_Empty> g_download_call;
bool g_download_pending = false;
pw::Status g_last_download_status;
size_t g_last_download_size = 0U;

void finishUpload(pw::Status status) {
  g_upload_handler.disarm();
  g_last_upload_status = status;
  g_upload_pending = false;
}

void finishDownload(pw::Status status) {
  g_last_download_size = status.ok() ? g_download_handler.writtenBytes() : 0U;
  g_download_handler.disarm();
  g_last_download_status = status;
  g_download_pending = false;
}

}  // namespace

void FileSystemClass::_resetUpload() {
  g_upload_handler.disarm();
  g_upload_call = {};
  if (g_upload_pending) {
    g_last_upload_status = pw::Status::Aborted();
  }
  g_upload_pending = false;
}

bool FileSystemClass::registerUploadHandler(
    pw::transfer::TransferService& service,
    pw::transfer::TransferThread& thread) {
  return g_upload_handler.attach(service, thread);
}

void FileSystemClass::unregisterUploadHandler(
    const pw::transfer::TransferService& service) {
  if (g_upload_handler_destroyed) return;
  if (g_upload_handler.detachFrom(service)) {
    _resetUpload();
  }
}

bool FileSystemClass::uploadPending() { return g_upload_pending; }

pw::Status FileSystemClass::lastUploadStatus() { return g_last_upload_status; }

bool FileSystemClass::upload(std::string_view path,
                             pw::span<const uint8_t> data) {
  const bool invalid = g_upload_pending || path.empty() || data.empty() ||
                       path.size() >= sizeof(rpc_pb_FileUpload{}.path) ||
                       data.size() > UINT32_MAX;
  if (invalid) return false;
  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    return false;
  }
  rpc_pb_FileUpload request = rpc_pb_FileUpload_init_default;
  bridge::pb::copy_string(request.path, sizeof(request.path), path);
  request.size = static_cast<uint32_t>(data.size());

  g_upload_handler.arm(pw::as_bytes(data));
  g_upload_pending = true;
  g_upload_call = Bridge.fileSystemClient().Upload(
      request,
      [](const rpc_pb_Empty&, pw::Status status) { finishUpload(status); },
      [](pw::Status status) { finishUpload(status); });
  return true;
}

void FileSystemClass::_resetDownload() {
  g_download_handler.disarm();
  g_download_call = {};
  if (g_download_pending) {
    g_last_download_status = pw::Status::Aborted();
    g_last_download_size = 0U;
  }
  g_download_pending = false;
}

bool FileSystemClass::registerDownloadHandler(
    pw::transfer::TransferService& service,
    pw::transfer::TransferThread& thread) {
  return g_download_handler.attach(service, thread);
}

void FileSystemClass::unregisterDownloadHandler(
    const pw::transfer::TransferService& service) {
  if (g_download_handler_destroyed) return;
  if (g_download_handler.detachFrom(service)) {
    _resetDownload();
  }
}

bool FileSystemClass::downloadPending() { return g_download_pending; }

pw::Status FileSystemClass::lastDownloadStatus() {
  return g_last_download_status;
}

size_t FileSystemClass::lastDownloadSize() { return g_last_download_size; }

bool FileSystemClass::download(std::string_view path, pw::span<uint8_t> dest) {
  const bool invalid = g_download_pending || path.empty() || dest.empty() ||
                       path.size() >= sizeof(rpc_pb_FileDownload{}.path);
  if (invalid) return false;
  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    return false;
  }
  rpc_pb_FileDownload request = rpc_pb_FileDownload_init_default;
  bridge::pb::copy_string(request.path, sizeof(request.path), path);

  g_download_handler.arm(pw::as_writable_bytes(dest));
  g_download_pending = true;
  g_last_download_size = 0U;
  g_download_call = Bridge.fileSystemClient().Download(
      request,
      [](const rpc_pb_Empty&, pw::Status status) { finishDownload(status); },
      [](pw::Status status) { finishDownload(status); });
  return true;
}

void FileSystemClass::remove(std::string_view path) {
  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    return;
  }
  rpc_pb_FileRemove p = rpc_pb_FileRemove_init_default;
  bridge::pb::copy_string(p.path, sizeof(p.path), path);

  (void)Bridge.fileSystemClient().Remove(
      p, nullptr, [](pw::Status status) { Bridge.emitStatus(status); });
}

void FileSystemClass::_onRemove(const rpc_pb_FileRemove& msg) {
  bridge::hal::removeFile(std::string_view(msg.path)).IgnoreError();
}

FileSystemType FileSystem;

#endif
