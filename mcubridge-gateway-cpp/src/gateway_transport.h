#pragma once

#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
#include <wolfssl/ssl.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <deque>
#include <filesystem>
#include <memory>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "pw_assert/check.h"
#include "pw_bytes/span.h"
#include "pw_chrono/system_clock.h"
#include "pw_hdlc/encoded_size.h"
#include "pw_hdlc/rpc_channel.h"
#include "pw_log/log.h"
#include "pw_metric/metric.h"
#include "pw_result/result.h"
#include "pw_rpc/channel.h"
#include "pw_status/status.h"
#include "pw_status/status_with_size.h"
#include "pw_status/try.h"
#include "pw_stream/stream.h"
#include "pw_string/string_builder.h"
#include "pw_sync/lock_annotations.h"
#include "pw_sync/mutex.h"
#include "pw_sync/scoped_locker.h"
#include "pw_sync/timed_thread_notification.h"

namespace mcubridge::gateway::transport {

inline constexpr uint64_t kRpcHdlcAddress = 1;
inline constexpr uint32_t kTransferWindowBytes = 16U * 1024U;
inline constexpr size_t kTransferChunkBytes = 1024U;
inline constexpr size_t kRpcEncodeBytes = 2048U;
// TelemetryReport/GetTelemetry can carry four bounded 2 KiB blobs.
inline constexpr size_t kHdlcDecodeBytes = 16U * 1024U;
inline constexpr size_t kTxQueueBytes = 64U * 1024U;
inline constexpr size_t kMaxSessions = 256U;

inline std::filesystem::path& StagingRootStorage() {
  static std::filesystem::path root;
  return root;
}

inline void SetStagingRoot(std::filesystem::path root) {
  StagingRootStorage() = std::move(root);
}

inline std::filesystem::path ClientStagingDir(const std::string& client_id) {
  const auto& root = StagingRootStorage();
  PW_CHECK(!root.empty());
  return root / "clients" / client_id;
}

inline std::filesystem::path DeviceStagingDir(const std::string& device_id) {
  const auto& root = StagingRootStorage();
  PW_CHECK(!root.empty());
  return root / "devices" / device_id;
}

inline void WriteGatewayLog(std::string_view entry) {
  static pw::sync::Mutex log_output_mutex;
  pw::ScopedLocker<pw::sync::Mutex> lock(log_output_mutex);
  std::fwrite(entry.data(), 1U, entry.size(), stderr);
  std::fputc('\n', stderr);
  std::fflush(stderr);
}

// Runtime metrics exported over upstream pw.metric.proto.MetricService on
// authenticated northbound client sessions. All PW_METRIC counters use
// pw::metric::TypedMetric<uint32_t> backed by lock-free std::atomic<uint32_t>
// saturating arithmetic, and the intrusive list topology is immutable after
// construction before accepting connections.
struct GatewayMetrics {
  GatewayMetrics() { root_groups.push_front(gateway_group); }
  GatewayMetrics(const GatewayMetrics&) = delete;
  GatewayMetrics& operator=(const GatewayMetrics&) = delete;

  pw::metric::MetricList root_metrics;
  pw::metric::GroupList root_groups;
  PW_METRIC_GROUP(gateway_group, "gateway");
  PW_METRIC(gateway_group, device_sessions_opened, "device_sessions_opened",
            0u);
  PW_METRIC(gateway_group, client_sessions_opened, "client_sessions_opened",
            0u);
  PW_METRIC(gateway_group, active_device_sessions, "active_device_sessions",
            0u);
  PW_METRIC(gateway_group, active_client_sessions, "active_client_sessions",
            0u);
  PW_METRIC(gateway_group, dispatches_total, "dispatches_total", 0u);
  PW_METRIC(gateway_group, dispatches_succeeded, "dispatches_succeeded", 0u);
  PW_METRIC(gateway_group, dispatches_failed, "dispatches_failed", 0u);
  PW_METRIC(gateway_group, telemetry_reports_total, "telemetry_reports_total",
            0u);
  PW_METRIC(gateway_group, pw_transfer_server_starts,
            "pw_transfer_server_starts", 0u);
  PW_METRIC(gateway_group, pw_transfer_server_completions,
            "pw_transfer_server_completions", 0u);
  PW_METRIC(gateway_group, pw_transfer_server_failures,
            "pw_transfer_server_failures", 0u);
  PW_METRIC(gateway_group, pw_transfer_server_aborts,
            "pw_transfer_server_aborts", 0u);
  PW_METRIC(gateway_group, pw_transfer_server_active,
            "pw_transfer_server_active", 0u);
  PW_METRIC(gateway_group, pw_transfer_server_duration_ms,
            "pw_transfer_server_duration_ms", 0u);
  PW_METRIC(gateway_group, client_rejections_total, "client_rejections_total",
            0u);
  PW_METRIC(gateway_group, acl_denials_total, "acl_denials_total", 0u);
};

// Pigweed NonSeekableReaderWriter over a non-blocking wolfSSL TLS 1.3 socket.
class TlsStream final : public pw::stream::NonSeekableReaderWriter {
 public:
  TlsStream(WOLFSSL* ssl, int fd, const std::atomic<bool>& stopping)
      : ssl_(ssl), fd_(fd), stopping_(stopping) {
    PW_CHECK_NOTNULL(ssl);
    PW_CHECK_INT_GE(fd_, 0);
  }
  TlsStream(const TlsStream&) = delete;
  TlsStream& operator=(const TlsStream&) = delete;

  pw::Status SetNonBlocking() const {
    const int flags = fcntl(fd_, F_GETFL, 0);
    if (flags < 0 || fcntl(fd_, F_SETFL, flags | O_NONBLOCK) != 0) {
      return pw::Status::Internal();
    }
    return pw::OkStatus();
  }

  void Stop() const { shutdown(fd_, SHUT_RDWR); }

  ~TlsStream() override PW_LOCKS_EXCLUDED(ssl_mutex_) {
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
      if (ssl_ != nullptr) {
        wolfSSL_shutdown(ssl_);
        wolfSSL_free(ssl_);
        ssl_ = nullptr;
      }
    }
    if (fd_ >= 0) close(fd_);
  }

 private:
  pw::StatusWithSize DoRead(pw::ByteSpan destination) override
      PW_LOCKS_EXCLUDED(ssl_mutex_) {
    while (!stopping_.load()) {
      size_t bytes_read = 0;
      int result = 0;
      int ssl_error = WOLFSSL_ERROR_NONE;
      {
        pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
        result = wolfSSL_read_ex(ssl_, destination.data(), destination.size(),
                                 &bytes_read);
        if (result != 1) ssl_error = wolfSSL_get_error(ssl_, result);
      }
      if (result == 1) {
        if (bytes_read == 0) return pw::StatusWithSize::OutOfRange();
        return pw::StatusWithSize(bytes_read);
      }
      if (ssl_error == WOLFSSL_ERROR_WANT_READ) {
        const pw::Status wait_status = Wait(POLLIN);
        if (!wait_status.ok()) return pw::StatusWithSize(wait_status, 0);
      } else if (ssl_error == WOLFSSL_ERROR_WANT_WRITE) {
        const pw::Status wait_status = Wait(POLLOUT);
        if (!wait_status.ok()) return pw::StatusWithSize(wait_status, 0);
      } else if (ssl_error == WOLFSSL_ERROR_ZERO_RETURN) {
        return pw::StatusWithSize::OutOfRange();
      } else {
        return pw::StatusWithSize::Internal();
      }
    }
    return pw::StatusWithSize::Cancelled();
  }

  pw::Status DoWrite(pw::ConstByteSpan source) override
      PW_LOCKS_EXCLUDED(ssl_mutex_) {
    size_t offset = 0;
    while (offset < source.size() && !stopping_.load()) {
      size_t written = 0;
      int result = 0;
      int ssl_error = WOLFSSL_ERROR_NONE;
      {
        pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
        result = wolfSSL_write_ex(ssl_, source.data() + offset,
                                  source.size() - offset, &written);
        if (result != 1) ssl_error = wolfSSL_get_error(ssl_, result);
      }
      if (result == 1) {
        if (written == 0) return pw::Status::Internal();
        offset += written;
      } else if (ssl_error == WOLFSSL_ERROR_WANT_READ) {
        PW_TRY(Wait(POLLIN));
      } else if (ssl_error == WOLFSSL_ERROR_WANT_WRITE) {
        PW_TRY(Wait(POLLOUT));
      } else {
        return pw::Status::Internal();
      }
    }
    return offset == source.size() ? pw::OkStatus() : pw::Status::Cancelled();
  }

  bool HasPending() PW_LOCKS_EXCLUDED(ssl_mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
    return wolfSSL_pending(ssl_) > 0;
  }

  pw::Status Wait(short events) PW_LOCKS_EXCLUDED(ssl_mutex_) {
    pollfd descriptor{fd_, events, 0};
    while (!stopping_.load()) {
      if ((events & POLLIN) != 0 && HasPending()) return pw::OkStatus();
      const int result = poll(&descriptor, 1, 250);
      if (result > 0) {
        if ((descriptor.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0) {
          return pw::Status::OutOfRange();
        }
        if ((descriptor.revents & events) != 0) return pw::OkStatus();
      } else if (result < 0 && errno != EINTR) {
        return pw::Status::Internal();
      }
    }
    return pw::Status::Cancelled();
  }

  pw::sync::Mutex ssl_mutex_;
  WOLFSSL* ssl_ PW_GUARDED_BY(ssl_mutex_);
  const int fd_;
  const std::atomic<bool>& stopping_;
};

class TlsQueueWriter final : public pw::stream::NonSeekableWriter {
 public:
  explicit TlsQueueWriter(size_t capacity) : capacity_(capacity) {
    PW_CHECK_UINT_GT(capacity_, 0U);
  }
  size_t AvailableWriteBytes() const PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return AvailableWriteBytesLocked();
  }
  pw::Result<std::vector<std::byte>> Pop(const std::atomic<bool>& stopping)
      PW_LOCKS_EXCLUDED(mutex_) {
    while (true) {
      {
        pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
        if (!queue_.empty()) {
          std::vector<std::byte> output = std::move(queue_.front());
          queue_.pop_front();
          queued_bytes_ -= output.size();
          return output;
        }
        if (stopped_ || stopping.load()) {
          return pw::Status::Cancelled();
        }
      }
      if (!ready_.try_acquire_for(pw::chrono::SystemClock::for_at_least(
              std::chrono::milliseconds(250)))) {
        return pw::Status::DeadlineExceeded();
      }
    }
  }
  void Stop() PW_LOCKS_EXCLUDED(mutex_) {
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
      stopped_ = true;
    }
    ready_.release();
  }

 protected:
  size_t ConservativeLimit(LimitType type) const override
      PW_LOCKS_EXCLUDED(mutex_) {
    return type == LimitType::kWrite ? AvailableWriteBytes() : 0U;
  }

 private:
  size_t AvailableWriteBytesLocked() const PW_EXCLUSIVE_LOCKS_REQUIRED(mutex_) {
    return capacity_ - queued_bytes_;
  }
  pw::Status DoWrite(pw::ConstByteSpan data) override
      PW_LOCKS_EXCLUDED(mutex_) {
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
      if (stopped_) return pw::Status::FailedPrecondition();
      if (data.size_bytes() > AvailableWriteBytesLocked())
        return pw::Status::ResourceExhausted();
      queue_.emplace_back(data.begin(), data.end());
      queued_bytes_ += data.size_bytes();
    }
    ready_.release();
    return pw::OkStatus();
  }
  const size_t capacity_;
  mutable pw::sync::Mutex mutex_;
  pw::sync::TimedThreadNotification ready_;
  std::deque<std::vector<std::byte>> queue_ PW_GUARDED_BY(mutex_);
  size_t queued_bytes_ PW_GUARDED_BY(mutex_) = 0;
  bool stopped_ PW_GUARDED_BY(mutex_) = false;
};

// Thread-safe wrapper over upstream pw::hdlc::RpcChannelOutput (which is
// explicitly single-threaded). Serializes whole HDLC frames into TlsQueueWriter
// and emits structured gateway backpressure/queue logs.
class HdlcChannelOutput final : public pw::rpc::ChannelOutput {
 public:
  HdlcChannelOutput(TlsQueueWriter& writer, uint64_t address)
      : pw::rpc::ChannelOutput("mcubridge-tls-hdlc"),
        address_(address),
        output_(writer, address, "mcubridge-tls-hdlc") {}

  pw::Status Send(pw::span<const std::byte> packet) override
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::Status status;
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
      status = output_.Send(packet);
    }
    if (status == pw::Status::ResourceExhausted()) {
      PW_LOG_WARN(
          "event=rpc_frame_queue_rejected frame_bytes=%zu frame_size=%zu",
          packet.size(), pw::hdlc::MaxEncodedFrameSize(address_, packet));
    } else if (!status.ok()) {
      PW_LOG_WARN("event=rpc_frame_queue_failed frame_bytes=%zu status=%s",
                  packet.size(), status.str());
    } else {
      PW_LOG_INFO("event=rpc_frame_queued frame_bytes=%zu", packet.size());
    }
    return status;
  }

 private:
  const uint64_t address_;
  pw::sync::Mutex mutex_;
  pw::hdlc::RpcChannelOutput output_ PW_GUARDED_BY(mutex_);
};

struct TlsContextDeleter {
  void operator()(WOLFSSL_CTX* context) const { wolfSSL_CTX_free(context); }
};

struct WolfSslRuntime {
  bool initialized = wolfSSL_Init() == WOLFSSL_SUCCESS;
  ~WolfSslRuntime() {
    if (initialized) (void)wolfSSL_Cleanup();
  }
};
using TlsContext = std::unique_ptr<WOLFSSL_CTX, TlsContextDeleter>;

inline pw::Result<TlsContext> CreateTlsContext(const std::string& certificate,
                                        const std::string& private_key,
                                        const std::string& client_ca,
                                        pw::StringBuilder& error) {
  TlsContext context(wolfSSL_CTX_new(wolfTLSv1_3_server_method()));
  if (!context) {
    error.clear();
    error << "wolfSSL_CTX_new failed";
    return pw::Status::Internal();
  }
  const auto configuration_error = [&error](const char* stage) {
    error.clear();
    error << "TLS certificate configuration failed: " << stage;
    return pw::Status::InvalidArgument();
  };
  // wolfTLSv1_3_server_method() already constrains this context to TLS 1.3.
  // Do not call wolfSSL_CTX_set_min_proto_version(): the pinned wolfSSL build
  // does not implement that OpenSSL compatibility setter consistently.
  if (wolfSSL_CTX_use_certificate_chain_file(
          context.get(), certificate.c_str()) != WOLFSSL_SUCCESS) {
    return configuration_error("server certificate chain");
  }
  if (wolfSSL_CTX_use_PrivateKey_file(context.get(), private_key.c_str(),
                                      WOLFSSL_FILETYPE_PEM) !=
      WOLFSSL_SUCCESS) {
    return configuration_error("server private key");
  }
  if (wolfSSL_CTX_check_private_key(context.get()) != WOLFSSL_SUCCESS) {
    return configuration_error("server certificate/private key mismatch");
  }
  if (wolfSSL_CTX_load_verify_locations(context.get(), client_ca.c_str(),
                                        nullptr) != WOLFSSL_SUCCESS) {
    return configuration_error("client CA bundle");
  }
  wolfSSL_CTX_set_verify_depth(context.get(), 4);
  wolfSSL_CTX_set_session_cache_mode(context.get(), WOLFSSL_SESS_CACHE_OFF);
  wolfSSL_CTX_set_options(context.get(),
                          WOLFSSL_OP_NO_RENEGOTIATION | WOLFSSL_OP_NO_TICKET);
  wolfSSL_CTX_set_mode(
      context.get(),
      static_cast<long>(WOLFSSL_MODE_ENABLE_PARTIAL_WRITE) |
          static_cast<long>(WOLFSSL_MODE_ACCEPT_MOVING_WRITE_BUFFER));
  wolfSSL_CTX_set_verify(context.get(),
                     WOLFSSL_VERIFY_PEER | WOLFSSL_VERIFY_FAIL_IF_NO_PEER_CERT,
                     nullptr);
  return context;
}

inline void ConfigureKeepalive(int fd) {
  int enabled = 1;
  (void)setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &enabled, sizeof(enabled));
#if defined(TCP_KEEPIDLE)
  int idle_seconds = 30;
  (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle_seconds,
                   sizeof(idle_seconds));
#endif
#if defined(TCP_KEEPINTVL)
  int interval_seconds = 10;
  (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &interval_seconds,
                   sizeof(interval_seconds));
#endif
#if defined(TCP_KEEPCNT)
  int probe_count = 3;
  (void)setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &probe_count,
                   sizeof(probe_count));
#endif
}

inline pw::Result<int> CreateListener(const std::string& bind_address,
                               const std::string& port,
                               pw::StringBuilder& error) {
  addrinfo hints{};
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_flags = AI_PASSIVE;
  addrinfo* addresses = nullptr;
  const char* host = bind_address == "*" ? nullptr : bind_address.c_str();
  const int lookup = getaddrinfo(host, port.c_str(), &hints, &addresses);
  if (lookup != 0) {
    error.clear();
    error << gai_strerror(lookup);
    return pw::Status::InvalidArgument();
  }
  int listener = -1;
  for (addrinfo* address = addresses; address != nullptr;
       address = address->ai_next) {
    listener =
        socket(address->ai_family, address->ai_socktype, address->ai_protocol);
    if (listener < 0) continue;
    int enabled = 1;
    setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &enabled, sizeof(enabled));
    if (bind(listener, address->ai_addr, address->ai_addrlen) == 0 &&
        listen(listener, 128) == 0)
      break;
    close(listener);
    listener = -1;
  }
  freeaddrinfo(addresses);
  if (listener < 0) {
    error.clear();
    error << "unable to bind TCP listener";
    return pw::Status::Unavailable();
  }
  return listener;
}

}  // namespace mcubridge::gateway::transport
