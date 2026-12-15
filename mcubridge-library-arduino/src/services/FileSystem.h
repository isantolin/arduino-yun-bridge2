#ifndef SERVICES_FILESYSTEM_H
#define SERVICES_FILESYSTEM_H


#include <string_view>
#include <pw_span/span.h>
#include <pw_status/status.h>
#include <pw_transfer/transfer.h>
#include <pw_transfer/transfer_thread.h>

#include "config/bridge_config.h"
#include "protocol/mcu_wire.pb.h"

class FileSystemClass {
 public:
  FileSystemClass() = default;
  static void remove(std::string_view path);

  static void _onRemove(const rpc_pb_FileRemove& msg);

  // ADR-0007 (E6): store `data` at `path` under the MPU file_system_root via
  // pw_transfer. The bytes are exposed read-only on FILE_UPLOAD_RESOURCE_ID
  // and must stay valid and unchanged until uploadPending() returns false.
  // Returns false when an upload is already running, the link is not ready,
  // or the arguments are invalid. One upload runs at a time.
  static bool upload(std::string_view path, pw::span<const uint8_t> data);
  static bool uploadPending();
  // Status reported by the daemon for the last finished upload.
  static pw::Status lastUploadStatus();
  static bool registerUploadHandler(pw::transfer::TransferService& service,
                                    pw::transfer::TransferThread& thread);
  static void unregisterUploadHandler(
      const pw::transfer::TransferService& service);
  static void _resetUpload();

  // ADR-0007 (E6): fetch `path` from the MPU file_system_root into `dest` via
  // pw_transfer. `dest` stays armed on FILE_DOWNLOAD_RESOURCE_ID until
  // downloadPending() returns false.
  static bool download(std::string_view path, pw::span<uint8_t> dest);
  static bool downloadPending();
  static pw::Status lastDownloadStatus();
  static size_t lastDownloadSize();
  static bool registerDownloadHandler(pw::transfer::TransferService& service,
                                      pw::transfer::TransferThread& thread);
  static void unregisterDownloadHandler(
      const pw::transfer::TransferService& service);
  static void _resetDownload();
};

using FileSystemType = FileSystemClass;
extern FileSystemType FileSystem;

#endif
