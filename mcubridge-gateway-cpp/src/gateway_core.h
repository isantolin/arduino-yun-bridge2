#pragma once

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wolfssl/openssl/x509v3.h>
#include <wolfssl/ssl.h>
#include <wolfssl/wolfcrypt/asn.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

#include "pw_assert/check.h"
#include "pw_bytes/span.h"
#include "pw_chrono/system_clock.h"
#include "pw_containers/vector.h"
#include "pw_log/log.h"
#include "pw_result/result.h"
#include "pw_status/status.h"
#include "pw_status/try.h"
#include "pw_stream/memory_stream.h"
#include "pw_string/string_builder.h"
#include "pw_sync/lock_annotations.h"
#include "pw_sync/mutex.h"
#include "pw_sync/scoped_locker.h"
#include "pw_transfer/handler.h"

namespace mcubridge::gateway::core {

constexpr std::string_view kDeviceIdentityPrefix = "spiffe://mcubridge/device/";
constexpr std::string_view kClientIdentityPrefix = "spiffe://mcubridge/client/";

// ADR-0007 staging layout. Every client and device gets a private directory
// under a root that the gateway owns (mode 0700, not a symlink); clients and
// devices live in separate namespaces so identities cannot collide.
constexpr uint32_t kDefaultTransferResource = 1U;
constexpr uint32_t kFileTransferResource = 2U;
constexpr size_t kFileStagingMaxBytes = 1024U * 1024U;

template <typename RegisterHandler, typename Rollback>
bool RegisterRequiredTransferHandlers(size_t required_count,
                                      RegisterHandler&& register_handler,
                                      Rollback&& rollback) {
  for (size_t index = 0; index < required_count; ++index) {
    if (!register_handler(index)) {
      rollback();
      return false;
    }
  }
  return true;
}

constexpr std::string_view kFileStagingName = "staging.bin";

// Creates `dir` if needed and verifies it is a real directory owned by this
// process with mode 0700; refuses symlinks and foreign owners.
inline pw::Status EnsurePrivateDirectory(const std::filesystem::path& dir,
                                         pw::StringBuilder& error) {
  std::error_code ec;
  std::filesystem::create_directories(dir, ec);
  struct stat info{};
  if (lstat(dir.c_str(), &info) != 0 || !S_ISDIR(info.st_mode)) {
    error.clear();
    error.Format("staging path is not a directory (or is a symlink): %s",
                 dir.c_str());
    return pw::Status::FailedPrecondition();
  }
  if (info.st_uid != geteuid()) {
    error.clear();
    error.Format("staging directory is owned by another user: %s", dir.c_str());
    return pw::Status::PermissionDenied();
  }
  if (chmod(dir.c_str(), S_IRWXU) != 0) {
    error.clear();
    error.Format("cannot set mode 0700 on staging directory: %s", dir.c_str());
    return pw::Status::Internal();
  }
  return pw::OkStatus();
}

inline pw::Status PrepareStagingRoot(const std::filesystem::path& root,
                                     pw::StringBuilder& error) {
  PW_TRY(EnsurePrivateDirectory(root, error));
  PW_TRY(EnsurePrivateDirectory(root / "clients", error));
  PW_TRY(EnsurePrivateDirectory(root / "devices", error));
  return pw::OkStatus();
}

inline void RemoveStagingDirectory(const std::filesystem::path& dir) {
  std::error_code ec;
  std::filesystem::remove_all(dir, ec);
}

enum class PeerRole { kDevice, kClient };

struct PeerIdentity {
  PeerRole role;
  std::string id;
};

inline bool IsValidPrincipalId(std::string_view id) {
  if (id.empty() || id.size() > 128U) return false;
  const auto is_alpha_numeric = [](unsigned char ch) {
    return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') ||
           (ch >= '0' && ch <= '9');
  };
  if (!is_alpha_numeric(static_cast<unsigned char>(id.front()))) return false;
  return std::all_of(id.begin() + 1, id.end(), [&](char value) {
    const auto ch = static_cast<unsigned char>(value);
    return is_alpha_numeric(ch) || ch == '-' || ch == '_';
  });
}

inline pw::Result<PeerIdentity> PeerIdentityFromCertificate(WOLFSSL* ssl) {
  if (wolfSSL_get_verify_result(ssl) != WOLFSSL_X509_V_OK) {
    return pw::Status::Unauthenticated();
  }
  WOLFSSL_X509* certificate = wolfSSL_get_peer_certificate(ssl);
  if (certificate == nullptr) {
    return pw::Status::Unauthenticated();
  }
  const unsigned int extension_flags =
      wolfSSL_X509_get_extension_flags(certificate);
  const unsigned int key_usage = wolfSSL_X509_get_key_usage(certificate);
  const unsigned int extended_key_usage =
      wolfSSL_X509_get_extended_key_usage(certificate);
  if (wolfSSL_X509_get_isCA(certificate) != 0 ||
      ((extension_flags & WOLFSSL_EXFLAG_KUSAGE) != 0U &&
       (key_usage & KU_DIGITAL_SIGNATURE) == 0U) ||
      ((extension_flags & WOLFSSL_EXFLAG_XKUSAGE) != 0U &&
       (extended_key_usage & (WOLFSSL_XKU_SSL_CLIENT | WOLFSSL_XKU_ANYEKU)) ==
           0U)) {
    wolfSSL_X509_free(certificate);
    return pw::Status::Unauthenticated();
  }
  auto* names = static_cast<WOLFSSL_GENERAL_NAMES*>(wolfSSL_X509_get_ext_d2i(
      certificate, WC_NID_subject_alt_name, nullptr, nullptr));
  std::optional<PeerIdentity> identity;
  size_t uri_san_count = 0;
  if (names != nullptr) {
    for (int i = 0; i < wolfSSL_sk_GENERAL_NAME_num(names); ++i) {
      const WOLFSSL_GENERAL_NAME* name =
          wolfSSL_sk_GENERAL_NAME_value(names, i);
      if (name == nullptr || name->type != WOLFSSL_GEN_URI) continue;
      if (++uri_san_count != 1U) {
        identity.reset();
        break;
      }
      const WOLFSSL_ASN1_STRING* uri = name->d.uniformResourceIdentifier;
      const unsigned char* raw = wolfSSL_ASN1_STRING_get0_data(uri);
      const int raw_size = wolfSSL_ASN1_STRING_length(uri);
      if (raw == nullptr || raw_size <= 0) continue;
      const std::string_view value(reinterpret_cast<const char*>(raw),
                                   static_cast<size_t>(raw_size));
      PeerRole role;
      std::string_view prefix;
      if (value.compare(0, kDeviceIdentityPrefix.size(),
                        kDeviceIdentityPrefix) == 0) {
        role = PeerRole::kDevice;
        prefix = kDeviceIdentityPrefix;
      } else if (value.compare(0, kClientIdentityPrefix.size(),
                               kClientIdentityPrefix) == 0) {
        role = PeerRole::kClient;
        prefix = kClientIdentityPrefix;
      } else {
        continue;
      }
      if (identity.has_value()) {
        identity.reset();
        break;
      }
      const std::string_view principal_id = value.substr(prefix.size());
      if (!IsValidPrincipalId(principal_id)) {
        identity.reset();
        break;
      }
      identity = PeerIdentity{role, std::string(principal_id)};
    }
  }
  wolfSSL_GENERAL_NAMES_free(names);
  wolfSSL_X509_free(certificate);
  if (uri_san_count != 1U || !identity.has_value()) {
    return pw::Status::InvalidArgument();
  }
  return std::move(*identity);
}

// Client -> device authorization (ADR-0007). Deny by default: a dispatch is
// allowed only when a rule names the client and matches the device and the
// operation. "*" matches any device or operation as a whole field; there is
// no partial wildcard. Rules are loaded once at startup and never mutated.
constexpr size_t kMaxAclRules = 256U;

class GatewayAcl {
 public:
  struct Rule {
    std::string client;
    std::string device;
    std::string operation;
  };

  static pw::Result<GatewayAcl> Load(const std::string& path,
                                     pw::StringBuilder& error) {
    GatewayAcl acl;
    if (path.empty()) return acl;
    std::ifstream input(path);
    if (!input) {
      error.clear();
      error.Format("cannot read ACL file %s", path.c_str());
      return pw::Status::NotFound();
    }
    std::string line;
    size_t line_number = 0;
    while (std::getline(input, line)) {
      ++line_number;
      const auto comment = line.find('#');
      if (comment != std::string::npos) line.erase(comment);
      auto next_token = [](std::string_view& sv) -> std::string_view {
        const auto start = sv.find_first_not_of(" \t\r\n");
        if (start == std::string_view::npos) {
          sv = {};
          return {};
        }
        sv.remove_prefix(start);
        const auto end = sv.find_first_of(" \t\r\n");
        if (end == std::string::npos) {
          const auto tok = sv;
          sv = {};
          return tok;
        }
        const auto tok = sv.substr(0, end);
        sv.remove_prefix(end);
        return tok;
      };
      std::string_view rest(line);
      const auto client_tok = next_token(rest);
      if (client_tok.empty()) continue;  // blank or comment-only line
      const auto device_tok = next_token(rest);
      const auto op_tok = next_token(rest);
      const auto extra_tok = next_token(rest);
      Rule rule{std::string(client_tok), std::string(device_tok),
                std::string(op_tok)};
      if (device_tok.empty() || op_tok.empty() || !extra_tok.empty() ||
          rule.client == "*") {
        error.clear();
        error.Format(
            "invalid ACL rule at %s:%zu (expected: <client> <device|*> "
            "<operation|*>)",
            path.c_str(), line_number);
        return pw::Status::InvalidArgument();
      }
      if (acl.rules_.full()) {
        error.clear();
        error.Format("ACL rule limit (%zu) exceeded at %s:%zu", kMaxAclRules,
                     path.c_str(), line_number);
        return pw::Status::ResourceExhausted();
      }
      acl.rules_.push_back(std::move(rule));
    }
    PW_LOG_INFO("event=acl_loaded rules=%zu", acl.rules_.size());
    return acl;
  }

  bool Allows(std::string_view client, std::string_view device,
              std::string_view operation) const {
    return std::any_of(rules_.begin(), rules_.end(), [&](const Rule& rule) {
      return rule.client == client &&
             (rule.device == "*" || rule.device == device) &&
             (rule.operation == "*" || rule.operation == operation);
    });
  }

  size_t size() const { return rules_.size(); }

 private:
  pw::Vector<Rule, kMaxAclRules> rules_;
};

constexpr size_t kMaxTelemetryDevices = 128U;
constexpr size_t kMaxTelemetryBlobBytes = 2048U;
constexpr size_t kMaxTelemetryTopicBytes = 128U;

constexpr uint32_t kDefaultDispatchTimeoutMs = 30'000U;
constexpr uint32_t kMaxDispatchTimeoutMs = 300'000U;

// A dispatch holds the device's dispatch mutex, so a client must not be able
// to keep it for an arbitrary time.
constexpr uint32_t ResolveDispatchTimeoutMs(uint32_t requested_ms) {
  if (requested_ms == 0U) {
    return kDefaultDispatchTimeoutMs;
  }
  return requested_ms < kMaxDispatchTimeoutMs ? requested_ms
                                              : kMaxDispatchTimeoutMs;
}
static_assert(ResolveDispatchTimeoutMs(0U) == kDefaultDispatchTimeoutMs);
static_assert(ResolveDispatchTimeoutMs(250U) == 250U);
static_assert(ResolveDispatchTimeoutMs(UINT32_MAX) == kMaxDispatchTimeoutMs);
constexpr auto kTelemetrySnapshotTtl = std::chrono::minutes(10);

struct TelemetrySnapshot {
  std::vector<std::byte> daemon_metrics;
  std::vector<std::byte> system_status;
  std::vector<std::byte> bridge_snapshot;
  std::vector<std::byte> handshake_snapshot;
  std::string event_topic;
  std::vector<std::byte> event_blob;
  uint64_t captured_at_unix_ms = 0;
};

class TelemetrySnapshotStore {
 public:
  using Clock = pw::chrono::SystemClock;
  using TimePoint = Clock::time_point;

  pw::Status Update(std::string_view device_id, TelemetrySnapshot snapshot,
                    TimePoint now = Clock::now()) {
    if (!IsValidPrincipalId(device_id) ||
        snapshot.daemon_metrics.size() > kMaxTelemetryBlobBytes ||
        snapshot.system_status.size() > kMaxTelemetryBlobBytes ||
        snapshot.bridge_snapshot.size() > kMaxTelemetryBlobBytes ||
        snapshot.handshake_snapshot.size() > kMaxTelemetryBlobBytes ||
        snapshot.event_topic.size() > kMaxTelemetryTopicBytes ||
        snapshot.event_blob.size() > kMaxTelemetryBlobBytes) {
      return pw::Status::InvalidArgument();
    }
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    PruneExpiredLocked(now);
    const std::string key(device_id);
    auto it = snapshots_.find(key);
    if (it == snapshots_.end() && snapshots_.size() >= kMaxTelemetryDevices) {
      const auto oldest = std::min_element(
          snapshots_.begin(), snapshots_.end(),
          [](const auto& lhs, const auto& rhs) {
            return lhs.second.last_access < rhs.second.last_access;
          });
      if (oldest != snapshots_.end()) {
        PW_LOG_WARN("event=telemetry_evicted devices=%zu", snapshots_.size());
        snapshots_.erase(oldest);
      }
      it = snapshots_.end();
    }
    if (it == snapshots_.end()) {
      snapshots_.emplace(key, Entry{std::move(snapshot), now, now});
      return pw::OkStatus();
    }
    TelemetrySnapshot& stored = it->second.snapshot;
    if (!snapshot.daemon_metrics.empty()) {
      stored.daemon_metrics = std::move(snapshot.daemon_metrics);
    }
    if (!snapshot.system_status.empty()) {
      stored.system_status = std::move(snapshot.system_status);
    }
    if (!snapshot.bridge_snapshot.empty()) {
      stored.bridge_snapshot = std::move(snapshot.bridge_snapshot);
    }
    if (!snapshot.handshake_snapshot.empty()) {
      stored.handshake_snapshot = std::move(snapshot.handshake_snapshot);
    }
    if (!snapshot.event_topic.empty() || !snapshot.event_blob.empty()) {
      stored.event_topic = std::move(snapshot.event_topic);
      stored.event_blob = std::move(snapshot.event_blob);
    }
    if (snapshot.captured_at_unix_ms != 0U) {
      stored.captured_at_unix_ms = snapshot.captured_at_unix_ms;
    }
    it->second.received_at = now;
    it->second.last_access = now;
    return pw::OkStatus();
  }

  pw::Result<TelemetrySnapshot> Get(std::string_view device_id,
                                    TimePoint now = Clock::now())
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    PruneExpiredLocked(now);
    const auto it = snapshots_.find(std::string(device_id));
    if (it == snapshots_.end()) return pw::Status::NotFound();
    it->second.last_access = now;
    return it->second.snapshot;
  }

  size_t size(TimePoint now = Clock::now()) PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    PruneExpiredLocked(now);
    return snapshots_.size();
  }

 private:
  struct Entry {
    TelemetrySnapshot snapshot;
    TimePoint received_at;
    TimePoint last_access;
  };

  void PruneExpiredLocked(TimePoint now) PW_EXCLUSIVE_LOCKS_REQUIRED(mutex_) {
    std::erase_if(snapshots_, [now](const auto& entry) {
      return now - entry.second.received_at >= kTelemetrySnapshotTtl;
    });
  }

  pw::sync::Mutex mutex_;
  std::unordered_map<std::string, Entry> snapshots_ PW_GUARDED_BY(mutex_);
};

class ClientSessionRegistry {
 public:
  pw::Status Register(const std::string& principal_id, const void* session)
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return sessions_.emplace(principal_id, session).second
               ? pw::OkStatus()
               : pw::Status::AlreadyExists();
  }
  void Unregister(const std::string& principal_id, const void* session)
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    const auto it = sessions_.find(principal_id);
    if (it != sessions_.end() && it->second == session) sessions_.erase(it);
  }
  size_t size() const PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return sessions_.size();
  }

 private:
  mutable pw::sync::Mutex mutex_;
  std::unordered_map<std::string, const void*> sessions_ PW_GUARDED_BY(mutex_);
};

class BufferTransferHandler final : public pw::transfer::Handler {
 public:
  BufferTransferHandler(uint32_t resource_id, pw::ByteSpan storage)
      : Handler(resource_id, static_cast<pw::stream::Reader*>(nullptr)),
        storage_(storage) {}

  pw::Status PrepareRead() override {
    PW_DCHECK(valid_bytes_ <= storage_.size());
    reader_.emplace(pw::ConstByteSpan(storage_.data(), valid_bytes_));
    set_reader(*reader_);
    return pw::OkStatus();
  }

  pw::Status PrepareWrite() override {
    writer_.emplace(storage_);
    set_writer(*writer_);
    return pw::OkStatus();
  }

  pw::Status FinalizeWrite(pw::Status status) override {
    if (status.ok() && writer_.has_value()) {
      valid_bytes_ = writer_->bytes_written();
    }
    return status;
  }

  size_t ResourceSize() const override { return valid_bytes_; }

 private:
  pw::ByteSpan storage_;
  size_t valid_bytes_{0};
  std::optional<pw::stream::MemoryReader> reader_;
  std::optional<pw::stream::MemoryWriter> writer_;
};

inline pw::Result<std::vector<std::byte>> ReadBoundedFile(
    const std::filesystem::path& target_path, size_t max_bytes) {
  int fd = -1;
  do {
    fd = open(target_path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  } while (fd < 0 && errno == EINTR);
  if (fd < 0) {
    return errno == ENOENT ? pw::Status::NotFound() : pw::Status::Internal();
  }
  struct stat info{};
  if (fstat(fd, &info) != 0) {
    close(fd);
    return pw::Status::Internal();
  }
  if (!S_ISREG(info.st_mode)) {
    close(fd);
    return pw::Status::NotFound();
  }
  if (info.st_size < 0 || static_cast<uint64_t>(info.st_size) > max_bytes) {
    close(fd);
    return pw::Status::ResourceExhausted();
  }
  const size_t file_size = static_cast<size_t>(info.st_size);
  std::vector<std::byte> bytes(file_size);
  size_t total_read = 0;
  while (total_read < file_size) {
    const ssize_t rc =
        read(fd, bytes.data() + total_read, file_size - total_read);
    if (rc < 0) {
      if (errno == EINTR) continue;
      close(fd);
      return pw::Status::Internal();
    }
    if (rc == 0) {
      close(fd);
      return pw::Status::DataLoss();
    }
    total_read += static_cast<size_t>(rc);
  }
  close(fd);
  return bytes;
}

inline pw::Status WriteAtomicFile(const std::filesystem::path& root_dir,
                                  const std::string& filename,
                                  pw::ConstByteSpan data) {
  const auto tmp_path = root_dir / ("." + filename + ".tmp");
  const auto target_path = root_dir / filename;
  int fd = -1;
  do {
    fd = open(tmp_path.c_str(),
              O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0600);
  } while (fd < 0 && errno == EINTR);
  if (fd < 0) {
    return pw::Status::Internal();
  }
  size_t total_written = 0;
  while (total_written < data.size()) {
    const ssize_t rc =
        write(fd, data.data() + total_written, data.size() - total_written);
    if (rc < 0) {
      if (errno == EINTR) continue;
      close(fd);
      unlink(tmp_path.c_str());
      return pw::Status::Internal();
    }
    if (rc == 0) {
      close(fd);
      unlink(tmp_path.c_str());
      return pw::Status::Internal();
    }
    total_written += static_cast<size_t>(rc);
  }
  close(fd);
  if (rename(tmp_path.c_str(), target_path.c_str()) != 0) {
    unlink(tmp_path.c_str());
    return pw::Status::Internal();
  }
  return pw::OkStatus();
}

class BoundedFileTransferHandler final : public pw::transfer::Handler {
 public:
  BoundedFileTransferHandler(uint32_t resource_id,
                             std::filesystem::path root_dir,
                             std::string filename,
                             size_t max_bytes = 1024 * 1024)
      : Handler(resource_id, static_cast<pw::stream::Reader*>(nullptr)),
        root_dir_(std::move(root_dir)),
        filename_(std::move(filename)),
        max_bytes_(max_bytes) {}

  ~BoundedFileTransferHandler() override { CloseFiles(); }

  pw::Status PrepareRead() override {
    CloseFiles();
    PW_TRY(ValidateFilename());
    PW_TRY_ASSIGN(file_bytes_,
                  ReadBoundedFile(root_dir_ / filename_, max_bytes_));
    reader_.emplace(pw::ConstByteSpan(file_bytes_));
    set_reader(*reader_);
    return pw::OkStatus();
  }

  void FinalizeRead(pw::Status) override { CloseFiles(); }

  pw::Status PrepareWrite() override {
    CloseFiles();
    PW_TRY(ValidateFilename());
    std::error_code ec;
    std::filesystem::create_directories(root_dir_, ec);
    std::filesystem::permissions(root_dir_,
                                 std::filesystem::perms::owner_read |
                                     std::filesystem::perms::owner_write |
                                     std::filesystem::perms::owner_exec,
                                 std::filesystem::perm_options::replace, ec);
    write_buffer_.resize(max_bytes_);
    writer_.emplace(pw::ByteSpan(write_buffer_));
    set_writer(*writer_);
    return pw::OkStatus();
  }

  pw::Status FinalizeWrite(pw::Status status) override {
    struct ScopeClose {
      BoundedFileTransferHandler& self;
      ~ScopeClose() { self.CloseFiles(); }
    } close_guard{*this};

    PW_TRY(status);
    if (!writer_.has_value()) {
      return pw::Status::FailedPrecondition();
    }
    const size_t written = writer_->bytes_written();
    if (written > max_bytes_) {
      return pw::Status::ResourceExhausted();
    }
    return WriteAtomicFile(root_dir_, filename_,
                           pw::ConstByteSpan(write_buffer_.data(), written));
  }

  size_t ResourceSize() const override {
    std::error_code ec;
    const auto target_path = root_dir_ / filename_;
    if (std::filesystem::is_regular_file(target_path, ec)) {
      return std::filesystem::file_size(target_path, ec);
    }
    return 0;
  }

 private:
  pw::Status ValidateFilename() const {
    if (filename_.empty() || filename_.find("..") != std::string::npos ||
        filename_.find('/') != std::string::npos ||
        filename_.find('\\') != std::string::npos) {
      return pw::Status::PermissionDenied();
    }
    return pw::OkStatus();
  }

  void CloseFiles() {
    reader_.reset();
    writer_.reset();
    file_bytes_.clear();
    file_bytes_.shrink_to_fit();
    write_buffer_.clear();
    write_buffer_.shrink_to_fit();
  }

  std::filesystem::path root_dir_;
  std::string filename_;
  size_t max_bytes_;
  std::vector<std::byte> file_bytes_;
  std::vector<std::byte> write_buffer_;
  std::optional<pw::stream::MemoryReader> reader_;
  std::optional<pw::stream::MemoryWriter> writer_;
};

}  // namespace mcubridge::gateway::core
