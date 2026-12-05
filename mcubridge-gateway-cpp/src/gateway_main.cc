#include <fcntl.h>
#include <getopt.h>
#include <netdb.h>
#include <wolfssl/ssl.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <deque>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <memory>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

#define PW_LOG_MODULE_NAME "GW"

#include "gateway/gateway_control.rpc.pwpb.h"
#include "pw_assert/check.h"
#include "pw_bytes/span.h"
#include "pw_chrono/system_clock.h"
#include "pw_hdlc/decoder.h"
#include "pw_hdlc/encoded_size.h"
#include "pw_hdlc/rpc_channel.h"
#include "pw_log/log.h"
#include "pw_log_basic/log_basic.h"
#include "pw_metric/metric.h"
#include "pw_metric/metric_service_pwpb.h"
#include "pw_result/result.h"
#include "pw_rpc/channel.h"
#include "pw_rpc/client.h"
#include "pw_rpc/packet_meta.h"
#include "pw_rpc/server.h"
#include "pw_status/status.h"
#include "pw_status/try.h"
#include "pw_stream/memory_stream.h"
#include "pw_stream/stream.h"
#include "pw_string/string_builder.h"
#include "pw_sync/lock_annotations.h"
#include "pw_sync/mutex.h"
#include "pw_sync/scoped_locker.h"
#include "pw_sync/timed_thread_notification.h"
#include "pw_thread/thread.h"
#include "pw_thread_stl/options.h"
#include "pw_transfer/handler.h"
#include "pw_transfer/transfer.h"
#include "pw_transfer/transfer_thread.h"

#include "gateway_core.h"

namespace {
using namespace mcubridge::gateway::core;

constexpr uint64_t kRpcHdlcAddress = 1;
constexpr uint32_t kTransferWindowBytes = 16U * 1024U;
constexpr size_t kTransferChunkBytes = 1024U;
constexpr size_t kRpcEncodeBytes = 2048U;
// TelemetryReport/GetTelemetry can carry four bounded 2 KiB blobs.
constexpr size_t kHdlcDecodeBytes = 16U * 1024U;
constexpr size_t kTxQueueBytes = 64U * 1024U;
constexpr size_t kMaxSessions = 256U;
std::filesystem::path g_staging_root;  // Set once in main() before sessions.
pw::sync::Mutex g_log_output_mutex;

void WriteGatewayLog(std::string_view entry)
    PW_LOCKS_EXCLUDED(g_log_output_mutex) {
  pw::ScopedLocker<pw::sync::Mutex> lock(g_log_output_mutex);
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

std::filesystem::path ClientStagingDir(const std::string& client_id) {
  PW_CHECK(!g_staging_root.empty());
  return g_staging_root / "clients" / client_id;
}

std::filesystem::path DeviceStagingDir(const std::string& device_id) {
  PW_CHECK(!g_staging_root.empty());
  return g_staging_root / "devices" / device_id;
}

std::atomic<bool> g_stopping{false};

void HandleSignal(int) { g_stopping.store(true); }

class TlsSocket {
 public:
  TlsSocket(WOLFSSL* ssl, int fd) : ssl_(ssl), fd_(fd) {
    PW_CHECK_NOTNULL(ssl);
    PW_CHECK_INT_GE(fd_, 0);
  }
  TlsSocket(const TlsSocket&) = delete;
  TlsSocket& operator=(const TlsSocket&) = delete;
  pw::Status SetNonBlocking() const {
    const int flags = fcntl(fd_, F_GETFL, 0);
    if (flags < 0 || fcntl(fd_, F_SETFL, flags | O_NONBLOCK) != 0) {
      return pw::Status::Internal();
    }
    return pw::OkStatus();
  }
  pw::Result<size_t> Read(pw::ByteSpan destination,
                          const std::atomic<bool>& stopping)
      PW_LOCKS_EXCLUDED(ssl_mutex_) {
    while (!stopping.load()) {
      size_t bytes_read = 0;
      int result;
      int ssl_error = WOLFSSL_ERROR_NONE;
      {
        pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
        result = wolfSSL_read_ex(ssl_, destination.data(), destination.size(),
                             &bytes_read);
        if (result != 1) ssl_error = wolfSSL_get_error(ssl_, result);
      }
      if (result == 1) {
        if (bytes_read == 0) return pw::Status::OutOfRange();
        return bytes_read;
      }
      if (ssl_error == WOLFSSL_ERROR_WANT_READ) {
        PW_TRY(Wait(POLLIN, stopping));
      } else if (ssl_error == WOLFSSL_ERROR_WANT_WRITE) {
        PW_TRY(Wait(POLLOUT, stopping));
      } else if (ssl_error == WOLFSSL_ERROR_ZERO_RETURN) {
        return pw::Status::OutOfRange();
      } else {
        return pw::Status::Internal();
      }
    }
    return pw::Status::Cancelled();
  }
  pw::Status Write(pw::ConstByteSpan source, const std::atomic<bool>& stopping)
      PW_LOCKS_EXCLUDED(ssl_mutex_) {
    size_t offset = 0;
    while (offset < source.size() && !stopping.load()) {
      size_t written = 0;
      int result;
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
        PW_TRY(Wait(POLLIN, stopping));
      } else if (ssl_error == WOLFSSL_ERROR_WANT_WRITE) {
        PW_TRY(Wait(POLLOUT, stopping));
      } else {
        return pw::Status::Internal();
      }
    }
    return offset == source.size() ? pw::OkStatus() : pw::Status::Cancelled();
  }
  void Stop() const { shutdown(fd_, SHUT_RDWR); }
  ~TlsSocket() PW_LOCKS_EXCLUDED(ssl_mutex_) {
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
  bool HasPending() PW_LOCKS_EXCLUDED(ssl_mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(ssl_mutex_);
    return wolfSSL_pending(ssl_) > 0;
  }
  pw::Status Wait(short events, const std::atomic<bool>& stopping)
      PW_LOCKS_EXCLUDED(ssl_mutex_) {
    pollfd descriptor{fd_, events, 0};
    while (!stopping.load()) {
      if ((events & POLLIN) != 0 && HasPending()) return pw::OkStatus();
      const int result = poll(&descriptor, 1, 250);
      if (result > 0) {
        if ((descriptor.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0)
          return pw::Status::OutOfRange();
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

class GatewaySession;

class DeviceSessionRegistry {
 public:
  pw::Status Register(const std::string& device_id,
                      std::shared_ptr<GatewaySession> session)
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return sessions_.emplace(device_id, std::move(session)).second
               ? pw::OkStatus()
               : pw::Status::AlreadyExists();
  }
  void Unregister(const std::string& device_id, const GatewaySession* session)
      PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    const auto it = sessions_.find(device_id);
    if (it != sessions_.end() && it->second.get() == session) {
      sessions_.erase(it);
    }
  }
  pw::Result<std::shared_ptr<GatewaySession>> Lookup(
      const std::string& device_id) PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    const auto it = sessions_.find(device_id);
    if (it == sessions_.end()) return pw::Status::NotFound();
    return it->second;
  }
  size_t size() const PW_LOCKS_EXCLUDED(mutex_) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return sessions_.size();
  }

 private:
  mutable pw::sync::Mutex mutex_;
  std::unordered_map<std::string, std::shared_ptr<GatewaySession>> sessions_
      PW_GUARDED_BY(mutex_);
};

class SessionControl {
 public:
  virtual ~SessionControl() = default;
  virtual void Run() = 0;
  virtual void Stop() = 0;
};

class DeviceTelemetryService final
    : public mcubridge::gateway::pw_rpc::pwpb::DeviceTelemetry::Service<
          DeviceTelemetryService> {
 public:
  DeviceTelemetryService(const std::string& device_id, GatewayMetrics& metrics,
                         TelemetrySnapshotStore& snapshots)
      : device_id_(device_id), metrics_(metrics), snapshots_(snapshots) {}

  pw::Status ReportTelemetry(
      const mcubridge::gateway::pwpb::TelemetryReport::Message& request,
      mcubridge::gateway::pwpb::TelemetryResponse::Message& response) {
    TelemetrySnapshot snapshot;
    snapshot.daemon_metrics.assign(request.daemon_metrics_blob.begin(),
                                   request.daemon_metrics_blob.end());
    snapshot.system_status.assign(request.system_status_blob.begin(),
                                  request.system_status_blob.end());
    snapshot.bridge_snapshot.assign(request.bridge_snapshot_blob.begin(),
                                    request.bridge_snapshot_blob.end());
    snapshot.handshake_snapshot.assign(request.handshake_snapshot_blob.begin(),
                                       request.handshake_snapshot_blob.end());
    snapshot.event_topic.assign(request.event_topic.begin(),
                                request.event_topic.end());
    snapshot.event_blob.assign(request.event_blob.begin(),
                               request.event_blob.end());
    snapshot.captured_at_unix_ms = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
            .count());
    PW_TRY(snapshots_.Update(device_id_, std::move(snapshot)));
    metrics_.telemetry_reports_total.Increment();
    PW_LOG_INFO(
        "device=%s event=telemetry_reported metrics_bytes=%zu status_bytes=%zu",
        device_id_.c_str(), request.daemon_metrics_blob.size(),
        request.system_status_blob.size());
    response.acknowledged = true;
    return pw::OkStatus();
  }

 private:
  const std::string& device_id_;
  GatewayMetrics& metrics_;
  TelemetrySnapshotStore& snapshots_;
};

void LogHandlerRegistrationFailure(std::string_view role,
                                   const std::string& principal_id,
                                   const pw::transfer::Handler& handler) {
  PW_LOG_ERROR("%.*s=%s event=transfer_handler_registration_failed resource=%u",
               static_cast<int>(role.size()), role.data(), principal_id.c_str(),
               static_cast<unsigned>(handler.id()));
}

class GatewayTransportSession : public SessionControl {
 public:
  GatewayTransportSession(WOLFSSL* ssl, int fd, std::string_view peer_role,
                          std::string peer_id,
                          std::filesystem::path staging_dir,
                          bool log_tx_frames, GatewayMetrics& metrics)
      : socket_(ssl, fd),
        peer_role_(peer_role),
        peer_id_(std::move(peer_id)),
        transfer_metrics_(metrics),
        staging_dir_(std::move(staging_dir)),
        log_tx_frames_(log_tx_frames),
        channel_output_(tx_writer_, kRpcHdlcAddress),
        server_channels_{pw::rpc::Channel::Create<1>(&channel_output_)},
        rpc_server_(server_channels_),
        transfer_thread_(pw::ByteSpan(transfer_chunk_),
                         pw::ByteSpan(transfer_encode_)),
        transfer_service_(
            transfer_thread_, kTransferWindowBytes,
            [this](uint32_t session_id, uint32_t resource_id) {
              OnTransferStart(session_id, resource_id);
            },
            [this](uint32_t session_id, pw::Status status) {
              OnTransferEnd(session_id, status);
            }),
        default_transfer_handler_(kDefaultTransferResource,
                                  pw::ByteSpan(transfer_buffer_)),
        file_transfer_handler_(kFileTransferResource, staging_dir_,
                               std::string(kFileStagingName),
                               kFileStagingMaxBytes),
        eeprom_transfer_handler_(kEepromTransferResource, staging_dir_,
                                 std::string(kEepromStagingName),
                                 kEepromResourceBytes),
        decoder_(pw::ByteSpan(decoder_storage_)) {}
  GatewayTransportSession(const GatewayTransportSession&) = delete;
  GatewayTransportSession& operator=(const GatewayTransportSession&) = delete;

  void Stop() override {
    stopping_.store(true);
    OnStopSignal();
    socket_.Stop();
    tx_writer_.Stop();
  }

 protected:
  void OnTransferStart(uint32_t session_id, uint32_t resource_id) {
    if (transfer_active_) {
      transfer_metrics_.pw_transfer_server_failures.Increment();
      return;
    }
    transfer_active_ = true;
    transfer_session_id_ = session_id;
    transfer_started_at_ = std::chrono::steady_clock::now();
    transfer_metrics_.pw_transfer_server_starts.Increment();
    transfer_metrics_.pw_transfer_server_active.Increment();
    (void)resource_id;
  }

  void OnTransferEnd(uint32_t session_id, pw::Status status) {
    if (!transfer_active_ || session_id != transfer_session_id_) {
      transfer_metrics_.pw_transfer_server_failures.Increment();
      return;
    }
    const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - transfer_started_at_);
    if (elapsed.count() > 0) {
      const auto max_ms = static_cast<int64_t>(UINT32_MAX);
      const uint32_t duration_ms = static_cast<uint32_t>(
          elapsed.count() > max_ms ? max_ms : elapsed.count());
      transfer_metrics_.pw_transfer_server_duration_ms.Increment(duration_ms);
    }
    if (status.ok()) {
      transfer_metrics_.pw_transfer_server_completions.Increment();
    } else if (status.code() == pw::Status::Aborted().code() ||
               status.code() == pw::Status::Cancelled().code()) {
      transfer_metrics_.pw_transfer_server_aborts.Increment();
    } else {
      transfer_metrics_.pw_transfer_server_failures.Increment();
    }
    transfer_metrics_.pw_transfer_server_active.Decrement();
    transfer_active_ = false;
  }

  virtual void RegisterRpcServices() = 0;
  virtual void UnregisterRpcServices() = 0;
  virtual void OnStopSignal() {}
  virtual pw::Status ProcessInboundPacket(pw::ConstByteSpan data) {
    return rpc_server_.ProcessPacket(data);
  }

  void RunTransportLoop() {
    if (stopping_.load()) return;

    // The transfer thread must run before handlers are registered:
    // TransferService::RegisterHandler() posts an event that only the running
    // thread can process, and returns false after the event-processing timeout
    // when the thread has not started, leaving the resource unregistered.
    pw::thread::stl::Options thread_options;
    transfer_worker_ =
        pw::thread::Thread(thread_options, transfer_thread_.AsFunction());

    RegisterRpcServices();
    services_registered_.store(true);
    const bool handlers_registered = RegisterRequiredTransferHandlers(
        3U,
        [this](size_t index) {
          switch (index) {
            case 0U:
              return RegisterTransferHandler(default_transfer_handler_,
                                              default_handler_registered_);
            case 1U:
              return RegisterTransferHandler(file_transfer_handler_,
                                              file_handler_registered_);
            case 2U:
              return RegisterTransferHandler(eeprom_transfer_handler_,
                                              eeprom_handler_registered_);
            default:
              return false;
          }
        },
        [this] {
          stopping_.store(true);
          socket_.Stop();
          tx_writer_.Stop();
          TerminateTransfer();
          UnregisterServices();
          RemoveStagingDirectory(staging_dir_);
        });
    if (!handlers_registered) {
      PW_LOG_ERROR(
          "%s=%s event=session_start_failed "
          "reason=transfer_handler_registration",
          peer_role_.data(), peer_id_.c_str());
      return;
    }

    tx_worker_ = pw::thread::Thread(thread_options, [this] { TransmitLoop(); });
    PW_LOG_INFO("%s=%s event=session_open", peer_role_.data(),
                peer_id_.c_str());
    ReceiveLoop();
    stopping_.store(true);
    OnStopSignal();
    socket_.Stop();
    tx_writer_.Stop();
    if (tx_worker_.joinable()) tx_worker_.join();
    TerminateTransfer();
    UnregisterServices();
    RemoveStagingDirectory(staging_dir_);
    PW_LOG_INFO("%s=%s event=session_closed", peer_role_.data(),
                peer_id_.c_str());
  }

  void CleanupTransport() {
    stopping_.store(true);
    OnStopSignal();
    TerminateTransfer();
    UnregisterServices();
    if (tx_worker_.joinable()) tx_worker_.join();
  }

  bool RegisterTransferHandler(pw::transfer::Handler& handler,
                               std::atomic<bool>& registered) {
    if (!transfer_service_.RegisterHandler(handler)) {
      LogHandlerRegistrationFailure(peer_role_, peer_id_, handler);
      return false;
    }
    registered.store(true);
    return true;
  }

  void UnregisterTransferHandlers() {
    if (default_handler_registered_.load()) {
      transfer_service_.UnregisterHandler(default_transfer_handler_);
      default_handler_registered_.store(false);
    }
    if (file_handler_registered_.load()) {
      transfer_service_.UnregisterHandler(file_transfer_handler_);
      file_handler_registered_.store(false);
    }
    if (eeprom_handler_registered_.load()) {
      transfer_service_.UnregisterHandler(eeprom_transfer_handler_);
      eeprom_handler_registered_.store(false);
    }
  }

  void TerminateTransfer() {
    bool expected = false;
    if (transfer_terminated_.compare_exchange_strong(expected, true)) {
      if (transfer_worker_.joinable()) {
        UnregisterTransferHandlers();
        transfer_thread_.Terminate();
        transfer_worker_.join();
      }
      // Termination may stop the transfer thread before it can deliver the
      // normal OnTransferEnd callback. Reconcile the active gauge after join,
      // when no callback can race this cleanup.
      if (transfer_active_) {
        transfer_metrics_.pw_transfer_server_aborts.Increment();
        transfer_metrics_.pw_transfer_server_active.Decrement();
        transfer_active_ = false;
      }
    }
  }

  void UnregisterServices() {
    bool expected = false;
    if (services_unregistered_.compare_exchange_strong(expected, true)) {
      if (services_registered_.load()) {
        UnregisterRpcServices();
        services_registered_.store(false);
      }
    }
  }

  void TransmitLoop() {
    while (!stopping_.load()) {
      auto frame = tx_writer_.Pop(stopping_);
      if (!frame.ok()) continue;
      if (!socket_.Write(*frame, stopping_).ok()) {
        if (log_tx_frames_) {
          PW_LOG_WARN("%s=%s event=tx_frame_failed frame_bytes=%zu",
                      peer_role_.data(), peer_id_.c_str(), frame->size());
        }
        stopping_.store(true);
        OnStopSignal();
        socket_.Stop();
        break;
      }
      if (log_tx_frames_) {
        PW_LOG_INFO("%s=%s event=tx_frame_sent frame_bytes=%zu",
                    peer_role_.data(), peer_id_.c_str(), frame->size());
      }
    }
  }

  void ReceiveLoop() {
    std::array<std::byte, 4096> input{};
    while (!stopping_.load()) {
      const pw::Result<size_t> received = socket_.Read(input, stopping_);
      if (!received.ok()) break;
      for (size_t i = 0; i < *received; ++i) {
        auto frame = decoder_.Process(input[i]);
        if (frame.status() == pw::Status::Unavailable()) continue;
        if (!frame.ok() || frame->address() != kRpcHdlcAddress) continue;
        const pw::Status status = ProcessInboundPacket(frame->data());
        if (!status.ok() && status != pw::Status::Unavailable()) {
          PW_LOG_WARN("%s=%s event=rpc_packet_rejected status=%u",
                      peer_role_.data(), peer_id_.c_str(),
                      static_cast<unsigned>(status.code()));
        }
      }
    }
  }

  TlsSocket socket_;
  std::string_view peer_role_;
  std::string peer_id_;
  GatewayMetrics& transfer_metrics_;
  std::filesystem::path staging_dir_;
  bool log_tx_frames_;
  TlsQueueWriter tx_writer_{kTxQueueBytes};
  HdlcChannelOutput channel_output_;
  std::array<pw::rpc::Channel, 1> server_channels_;
  pw::rpc::Server rpc_server_;
  std::array<std::byte, kTransferChunkBytes> transfer_chunk_{};
  std::array<std::byte, kRpcEncodeBytes> transfer_encode_{};
  pw::transfer::Thread<1, 1> transfer_thread_;
  pw::transfer::TransferService transfer_service_;
  pw::thread::Thread transfer_worker_;
  std::array<std::byte, 64 * 1024> transfer_buffer_{};
  BufferTransferHandler default_transfer_handler_;
  BoundedFileTransferHandler file_transfer_handler_;
  BoundedFileTransferHandler eeprom_transfer_handler_;
  std::array<std::byte, kHdlcDecodeBytes> decoder_storage_{};
  pw::hdlc::Decoder decoder_;
  std::atomic<bool> stopping_{false};
  uint32_t transfer_session_id_ = 0U;
  std::chrono::steady_clock::time_point transfer_started_at_{};
  bool transfer_active_ = false;
  std::atomic<bool> default_handler_registered_{false};
  std::atomic<bool> file_handler_registered_{false};
  std::atomic<bool> eeprom_handler_registered_{false};
  std::atomic<bool> transfer_terminated_{false};
  std::atomic<bool> services_registered_{false};
  std::atomic<bool> services_unregistered_{false};
  pw::thread::Thread tx_worker_;
};

class GatewaySession final
    : public GatewayTransportSession,
      public std::enable_shared_from_this<GatewaySession> {
 public:
  GatewaySession(WOLFSSL* ssl, int fd, std::string device_id,
                 DeviceSessionRegistry& registry, GatewayMetrics& metrics,
                 TelemetrySnapshotStore& snapshots)
      : GatewayTransportSession(ssl, fd, "device", device_id,
                                DeviceStagingDir(device_id),
                                /*log_tx_frames=*/false, metrics),
        registry_(registry),
        metrics_(metrics),
        client_channels_{pw::rpc::Channel::Create<1>(&channel_output_)},
        rpc_client_(client_channels_),
        device_id_(std::move(device_id)),
        telemetry_service_(device_id_, metrics_, snapshots),
        edge_control_client_(rpc_client_, 1) {}
  GatewaySession(const GatewaySession&) = delete;
  GatewaySession& operator=(const GatewaySession&) = delete;

  void Run() override {
    if (!socket_.SetNonBlocking().ok()) return;
    if (!registry_.Register(device_id_, shared_from_this()).ok()) {
      metrics_.client_rejections_total.Increment();
      PW_LOG_WARN("device=%s event=session_rejected reason=duplicate_session",
                  device_id_.c_str());
      return;
    }
    metrics_.device_sessions_opened.Increment();
    metrics_.active_device_sessions.Increment();
    struct RegistrationGuard {
      DeviceSessionRegistry& registry;
      GatewayMetrics& metrics;
      const std::string& device_id;
      const GatewaySession* session;
      ~RegistrationGuard() {
        registry.Unregister(device_id, session);
        metrics.active_device_sessions.Decrement();
        PW_LOG_INFO("device=%s event=session_unregistered", device_id.c_str());
      }
    } registration{registry_, metrics_, device_id_, this};

    RunTransportLoop();
  }

  ~GatewaySession() override { CleanupTransport(); }

  pw::Status Dispatch(
      const mcubridge::gateway::pwpb::DispatchRequest::Message& request,
      mcubridge::gateway::pwpb::DispatchResponse::Message& response)
      PW_LOCKS_EXCLUDED(dispatch_mutex_) {
    if (stopping_.load()) {
      return pw::Status::Unavailable();
    }

    pw::ScopedLocker<pw::sync::Mutex> session_lock(dispatch_mutex_);
    // Drain any stale wakeup before re-checking stopping_ so a concurrent
    // Stop() or disconnect cannot race past our wait loop.
    static_cast<void>(dispatch_done_.try_acquire());
    if (stopping_.load()) {
      return pw::Status::Unavailable();
    }

    mcubridge::gateway::pwpb::EdgeDispatchRequest::Message edge_req{};
    edge_req.operation = request.operation;
    edge_req.request_payload = request.request_payload;
    edge_req.timeout_ms = request.timeout_ms;

    struct DispatchContext {
      explicit DispatchContext(pw::sync::TimedThreadNotification& notification)
          : done(notification) {}
      pw::sync::TimedThreadNotification& done;
      std::atomic<bool> completed{false};
      pw::Status call_status = pw::OkStatus();
      uint32_t status_code = 0;
      std::vector<std::byte> response_payload;
    } ctx(dispatch_done_);

    const uint32_t timeout =
        request.timeout_ms > 0 ? request.timeout_ms : 30000U;
    const auto deadline = pw::chrono::SystemClock::TimePointAfterAtLeast(
        pw::chrono::SystemClock::for_at_least(
            std::chrono::milliseconds(timeout)));

    {
      auto call = edge_control_client_.Dispatch(
          edge_req,
          [&ctx](const mcubridge::gateway::pwpb::EdgeDispatchResponse::Message&
                     edge_resp,
                 pw::Status status) {
            ctx.call_status = status;
            ctx.status_code = edge_resp.status_code;
            ctx.response_payload.assign(edge_resp.response_payload.begin(),
                                        edge_resp.response_payload.end());
            ctx.completed.store(true, std::memory_order_release);
            PW_LOG_INFO(
                "event=edge_dispatch_response_received status=%s "
                "device_status=%u payload_bytes=%zu",
                status.str(), static_cast<unsigned>(edge_resp.status_code),
                edge_resp.response_payload.size());
            ctx.done.release();
          },
          [&ctx](pw::Status status) {
            ctx.call_status = status;
            ctx.completed.store(true, std::memory_order_release);
            PW_LOG_WARN("event=edge_dispatch_rpc_error status=%s",
                        status.str());
            ctx.done.release();
          });

      if (!call.active()) {
        PW_LOG_WARN("event=edge_dispatch_call_inactive");
        return pw::Status::Unavailable();
      }
      PW_LOG_INFO("event=edge_dispatch_call_started timeout_ms=%u",
                  static_cast<unsigned>(timeout));

      while (!ctx.completed.load(std::memory_order_acquire) &&
             !stopping_.load()) {
        if (!dispatch_done_.try_acquire_until(deadline)) {
          break;
        }
      }

      if (!ctx.completed.load(std::memory_order_acquire)) {
        call.Cancel().IgnoreError();
      }
    }  // Destroys `call` and waits for any in-flight RPC callback to finish.

    if (!ctx.completed.load(std::memory_order_acquire)) {
      return stopping_.load() ? pw::Status::Unavailable()
                              : pw::Status::DeadlineExceeded();
    }

    PW_TRY(ctx.call_status);
    response.status_code = ctx.status_code;
    response.response_payload.assign(ctx.response_payload.begin(),
                                     ctx.response_payload.end());
    return pw::OkStatus();
  }

  const std::string& device_id() const { return device_id_; }
  pw::sync::Mutex& staging_mutex() const PW_LOCK_RETURNED(staging_mutex_) {
    return staging_mutex_;
  }

 private:
  void RegisterRpcServices() override {
    rpc_server_.RegisterService(telemetry_service_, transfer_service_);
  }

  void UnregisterRpcServices() override {
    rpc_server_.UnregisterService(telemetry_service_, transfer_service_);
  }

  void OnStopSignal() override { dispatch_done_.release(); }

  pw::Status ProcessInboundPacket(pw::ConstByteSpan data) override {
    const pw::Result<pw::rpc::PacketMeta> meta =
        pw::rpc::PacketMeta::FromBuffer(data);
    if (!meta.ok()) {
      PW_LOG_WARN("device=%s event=rpc_packet_corrupt", device_id_.c_str());
      return pw::OkStatus();
    }
    if (meta->destination_is_client()) {
      const pw::Status status = rpc_client_.ProcessPacket(data);
      if (!status.ok() && status != pw::Status::Unavailable()) {
        PW_LOG_WARN("device=%s event=rpc_client_packet_rejected status=%s",
                    device_id_.c_str(), status.str());
      }
      return status;
    }
    if (meta->destination_is_server()) {
      return rpc_server_.ProcessPacket(data);
    }
    return pw::Status::InvalidArgument();
  }

  DeviceSessionRegistry& registry_;
  GatewayMetrics& metrics_;
  std::array<pw::rpc::Channel, 1> client_channels_;
  pw::rpc::Client rpc_client_;
  std::string device_id_;
  DeviceTelemetryService telemetry_service_;
  mutable pw::sync::Mutex staging_mutex_;
  pw::sync::Mutex dispatch_mutex_ PW_ACQUIRED_AFTER(staging_mutex_);
  mcubridge::gateway::pw_rpc::pwpb::EdgeControl::Client edge_control_client_
      PW_GUARDED_BY(dispatch_mutex_);
  pw::sync::TimedThreadNotification dispatch_done_;
};

class GatewayControlService final
    : public mcubridge::gateway::pw_rpc::pwpb::GatewayControl::Service<
          GatewayControlService> {
 public:
  GatewayControlService(DeviceSessionRegistry& devices,
                        ClientSessionRegistry& clients, const GatewayAcl& acl,
                        GatewayMetrics& metrics,
                        TelemetrySnapshotStore& snapshots,
                        std::string client_id)
      : devices_(devices),
        clients_(clients),
        acl_(acl),
        metrics_(metrics),
        snapshots_(snapshots),
        client_id_(std::move(client_id)) {}

  pw::Status Health(
      const mcubridge::gateway::pwpb::HealthRequest::Message&,
      mcubridge::gateway::pwpb::HealthResponse::Message& response) {
    response.ready = true;
    response.active_device_sessions = static_cast<uint32_t>(devices_.size());
    response.active_client_sessions = static_cast<uint32_t>(clients_.size());
    return pw::OkStatus();
  }

  pw::Status Dispatch(
      const mcubridge::gateway::pwpb::DispatchRequest::Message& request,
      mcubridge::gateway::pwpb::DispatchResponse::Message& response) {
    metrics_.dispatches_total.Increment();
    const pw::Status status = ExecuteDispatch(request, response);
    if (status.ok()) {
      metrics_.dispatches_succeeded.Increment();
    } else {
      metrics_.dispatches_failed.Increment();
    }
    return status;
  }

  pw::Status GetTelemetry(
      const mcubridge::gateway::pwpb::GetTelemetryRequest::Message& request,
      mcubridge::gateway::pwpb::TelemetrySnapshotResponse::Message& response) {
    const std::string target_id(request.target_device_id);
    constexpr std::string_view operation =
        "mcubridge.gateway.GatewayControl/GetTelemetry";
    // Check authorization before looking up the snapshot to avoid leaking
    // whether a device has recently reported telemetry.
    if (!acl_.Allows(client_id_, target_id, operation)) {
      metrics_.acl_denials_total.Increment();
      PW_LOG_WARN("client=%s event=telemetry_query_denied target=%s",
                  client_id_.c_str(), target_id.c_str());
      return pw::Status::PermissionDenied();
    }
    PW_TRY_ASSIGN(TelemetrySnapshot snapshot, snapshots_.Get(target_id));
    response.daemon_metrics_blob.assign(snapshot.daemon_metrics.begin(),
                                        snapshot.daemon_metrics.end());
    response.system_status_blob.assign(snapshot.system_status.begin(),
                                        snapshot.system_status.end());
    response.bridge_snapshot_blob.assign(snapshot.bridge_snapshot.begin(),
                                          snapshot.bridge_snapshot.end());
    response.handshake_snapshot_blob.assign(snapshot.handshake_snapshot.begin(),
                                             snapshot.handshake_snapshot.end());
    response.event_topic.assign(snapshot.event_topic.begin(),
                                snapshot.event_topic.end());
    response.event_blob.assign(snapshot.event_blob.begin(),
                               snapshot.event_blob.end());
    response.captured_at_unix_ms = snapshot.captured_at_unix_ms;
    return pw::OkStatus();
  }

 private:
  pw::Status StageClientFileToDevice(
      const GatewaySession& target, const std::filesystem::path& client_file,
      const std::filesystem::path& device_file) const
      PW_EXCLUSIVE_LOCKS_REQUIRED(target.staging_mutex()) {
    const std::string& target_id = target.device_id();
    std::error_code ec;
    if (!std::filesystem::is_regular_file(client_file, ec)) {
      PW_LOG_WARN("client=%s event=dispatch_missing_staging target=%s",
                  client_id_.c_str(), target_id.c_str());
      return pw::Status::FailedPrecondition();
    }
    pw::StringBuffer<256> error;
    if (!EnsurePrivateDirectory(DeviceStagingDir(target_id), error).ok()) {
      PW_LOG_ERROR("client=%s event=dispatch_staging_error target=%s detail=%s",
                   client_id_.c_str(), target_id.c_str(), error.c_str());
      return pw::Status::Internal();
    }
    std::filesystem::rename(client_file, device_file, ec);
    if (ec) {
      PW_LOG_ERROR("client=%s event=dispatch_staging_error target=%s",
                   client_id_.c_str(), target_id.c_str());
      return pw::Status::Internal();
    }
    return pw::OkStatus();
  }

  pw::Status StageDeviceFileToClient(
      const GatewaySession& target, const std::filesystem::path& device_file,
      const std::filesystem::path& client_file) const
      PW_EXCLUSIVE_LOCKS_REQUIRED(target.staging_mutex()) {
    const std::string& target_id = target.device_id();
    std::error_code ec;
    if (!std::filesystem::is_regular_file(device_file, ec)) {
      PW_LOG_WARN("client=%s event=dispatch_missing_staging target=%s",
                  client_id_.c_str(), target_id.c_str());
      return pw::Status::NotFound();
    }
    pw::StringBuffer<256> error;
    if (!EnsurePrivateDirectory(ClientStagingDir(client_id_), error).ok()) {
      std::filesystem::remove(device_file, ec);
      return pw::Status::Internal();
    }
    std::filesystem::rename(device_file, client_file, ec);
    if (ec) {
      std::filesystem::remove(device_file, ec);
      return pw::Status::Internal();
    }
    return pw::OkStatus();
  }

  pw::Status ExecuteDispatch(
      const mcubridge::gateway::pwpb::DispatchRequest::Message& request,
      mcubridge::gateway::pwpb::DispatchResponse::Message& response) {
    const std::string target_id(request.target_device_id);
    const std::string_view op(request.operation);
    // Checked before the device lookup so a denied client cannot probe which
    // devices are connected.
    if (!acl_.Allows(client_id_, target_id, op)) {
      metrics_.acl_denials_total.Increment();
      PW_LOG_WARN("client=%s event=dispatch_denied target=%s operation=%.*s",
                  client_id_.c_str(), target_id.c_str(),
                  static_cast<int>(op.size()), op.data());
      return pw::Status::PermissionDenied();
    }
    PW_TRY_ASSIGN(auto session, devices_.Lookup(target_id));

    // Operations that move a staged file between the client's and the
    // device's private directories (ADR-0007). Push consumes the client's
    // copy; the device copy is removed once the daemon has read it. Fetch
    // hands the daemon's copy to the client.
    struct StagedOperation {
      std::string_view operation;
      std::string_view filename;
      bool to_device;
    };
    static constexpr std::array<StagedOperation, 4> kStagedOperations{{
        {"rpc.pb.FileTransferService/PushToLinux", kFileStagingName, true},
        {"rpc.pb.FileTransferService/FetchFromLinux", kFileStagingName, false},
        // ADR-0007: the EEPROM image travels through eeprom.bin.
        {"rpc.pb.EepromService/Write", kEepromStagingName, true},
        {"rpc.pb.EepromService/Read", kEepromStagingName, false},
    }};
    const auto staged_it = std::find_if(
        kStagedOperations.begin(), kStagedOperations.end(),
        [op](const StagedOperation& candidate) {
          return candidate.operation == op;
        });
    const StagedOperation* staged =
        staged_it == kStagedOperations.end() ? nullptr : &*staged_it;

    GatewaySession& target = *session;
    const auto dispatch_and_log = [&]() -> pw::Status {
      const pw::Status status = target.Dispatch(request, response);
      PW_LOG_INFO(
          "client=%s event=dispatch_completed target=%s operation=%.*s "
          "status=%s device_status=%u",
          client_id_.c_str(), target_id.c_str(), static_cast<int>(op.size()),
          op.data(), status.str(), static_cast<unsigned>(response.status_code));
      return status;
    };

    if (staged == nullptr) {
      return dispatch_and_log();
    }

    // Serialize staged file moves and the device dispatch per target device so
    // concurrent clients cannot overwrite or consume each other's staging file.
    pw::ScopedLocker<pw::sync::Mutex> staging_lock(target.staging_mutex());
    const auto client_file = ClientStagingDir(client_id_) / staged->filename;
    const auto device_file = DeviceStagingDir(target_id) / staged->filename;
    if (staged->to_device) {
      PW_TRY(StageClientFileToDevice(target, client_file, device_file));
    }

    const pw::Status status = dispatch_and_log();

    if (staged->to_device) {
      std::error_code ec;
      std::filesystem::remove(device_file, ec);
    } else if (status.ok()) {
      PW_TRY(StageDeviceFileToClient(target, device_file, client_file));
    }

    return status;
  }

  DeviceSessionRegistry& devices_;
  ClientSessionRegistry& clients_;
  const GatewayAcl& acl_;
  GatewayMetrics& metrics_;
  TelemetrySnapshotStore& snapshots_;
  std::string client_id_;
};

class GatewayClientSession final : public GatewayTransportSession {
 public:
  GatewayClientSession(WOLFSSL* ssl, int fd, std::string client_id,
                       DeviceSessionRegistry& devices,
                       ClientSessionRegistry& clients, const GatewayAcl& acl,
                       GatewayMetrics& metrics,
                       TelemetrySnapshotStore& snapshots)
      : GatewayTransportSession(ssl, fd, "client", client_id,
                                ClientStagingDir(client_id),
                                /*log_tx_frames=*/true, metrics),
        clients_(clients),
        metrics_(metrics),
        client_id_(std::move(client_id)),
        control_service_(devices, clients, acl, metrics, snapshots, client_id_),
        metric_service_(metrics.root_metrics, metrics.root_groups) {}
  GatewayClientSession(const GatewayClientSession&) = delete;
  GatewayClientSession& operator=(const GatewayClientSession&) = delete;

  void Run() override {
    if (!socket_.SetNonBlocking().ok()) return;
    if (!clients_.Register(client_id_, this).ok()) {
      metrics_.client_rejections_total.Increment();
      PW_LOG_WARN("client=%s event=session_rejected reason=duplicate_session",
                  client_id_.c_str());
      return;
    }
    metrics_.client_sessions_opened.Increment();
    metrics_.active_client_sessions.Increment();
    struct RegistrationGuard {
      ClientSessionRegistry& registry;
      GatewayMetrics& metrics;
      const std::string& client_id;
      const void* session;
      ~RegistrationGuard() {
        registry.Unregister(client_id, session);
        metrics.active_client_sessions.Decrement();
        PW_LOG_INFO("client=%s event=session_unregistered", client_id.c_str());
      }
    } registration{clients_, metrics_, client_id_, this};

    RunTransportLoop();
  }

  ~GatewayClientSession() override { CleanupTransport(); }

 private:
  void RegisterRpcServices() override {
    rpc_server_.RegisterService(control_service_, transfer_service_,
                                metric_service_);
  }

  void UnregisterRpcServices() override {
    rpc_server_.UnregisterService(control_service_, transfer_service_,
                                  metric_service_);
  }

  ClientSessionRegistry& clients_;
  GatewayMetrics& metrics_;
  std::string client_id_;
  GatewayControlService control_service_;
  pw::metric::MetricService metric_service_;
};

struct SessionTask {
  SessionTask(int client_fd, WOLFSSL_CTX* tls_context,
              DeviceSessionRegistry& device_registry,
              ClientSessionRegistry& client_registry, const GatewayAcl& acl,
              GatewayMetrics& metrics,
              TelemetrySnapshotStore& telemetry_snapshots)
      : context(tls_context),
        devices(device_registry),
        clients(client_registry),
        acl_ref(acl),
        metrics_ref(metrics),
        telemetry_snapshots_ref(telemetry_snapshots),
        fd(client_fd) {}

  void Stop() PW_LOCKS_EXCLUDED(mutex) {
    std::shared_ptr<SessionControl> active_session;
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex);
      if (session != nullptr) {
        active_session = session;
      } else if (fd >= 0) {
        shutdown(fd, SHUT_RDWR);
      }
    }
    if (active_session != nullptr) {
      active_session->Stop();
    }
  }

  void CloseFd() PW_LOCKS_EXCLUDED(mutex) {
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex);
    if (fd >= 0) {
      close(fd);
      fd = -1;
    }
  }

  void Run() PW_LOCKS_EXCLUDED(mutex) {
    int client_fd = -1;
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex);
      client_fd = fd;
    }
    WOLFSSL* ssl = wolfSSL_new(context);
    if (ssl == nullptr) {
      metrics_ref.client_rejections_total.Increment();
      CloseFd();
      done.store(true);
      return;
    }
    wolfSSL_set_fd(ssl, client_fd);
    timeval handshake_timeout{5, 0};
    setsockopt(client_fd, SOL_SOCKET, SO_RCVTIMEO, &handshake_timeout,
               sizeof(handshake_timeout));
    setsockopt(client_fd, SOL_SOCKET, SO_SNDTIMEO, &handshake_timeout,
               sizeof(handshake_timeout));
    if (wolfSSL_accept(ssl) != 1) {
      metrics_ref.client_rejections_total.Increment();
      PW_LOG_WARN("event=client_rejected reason=tls_handshake_failed");
      wolfSSL_free(ssl);
      CloseFd();
      done.store(true);
      return;
    }
    auto identity = PeerIdentityFromCertificate(ssl);
    if (!identity.ok()) {
      metrics_ref.client_rejections_total.Increment();
      PW_LOG_WARN("event=client_rejected reason=missing_or_invalid_uri_san");
      wolfSSL_shutdown(ssl);
      wolfSSL_free(ssl);
      CloseFd();
      done.store(true);
      return;
    }
    std::shared_ptr<SessionControl> active_session;
    if (identity->role == PeerRole::kDevice) {
      active_session = std::make_shared<GatewaySession>(
          ssl, client_fd, std::move(identity->id), devices, metrics_ref,
          telemetry_snapshots_ref);
    } else {
      active_session = std::make_shared<GatewayClientSession>(
          ssl, client_fd, std::move(identity->id), devices, clients, acl_ref,
          metrics_ref, telemetry_snapshots_ref);
    }
    {
      pw::ScopedLocker<pw::sync::Mutex> lock(mutex);
      session = active_session;
      fd = -1;
    }
    active_session->Run();
    done.store(true);
  }

  WOLFSSL_CTX* context{nullptr};
  DeviceSessionRegistry& devices;
  ClientSessionRegistry& clients;
  const GatewayAcl& acl_ref;
  GatewayMetrics& metrics_ref;
  TelemetrySnapshotStore& telemetry_snapshots_ref;
  std::atomic<bool> done{false};
  pw::sync::Mutex mutex;
  int fd PW_GUARDED_BY(mutex) = -1;
  std::shared_ptr<SessionControl> session PW_GUARDED_BY(mutex);
  pw::thread::Thread worker;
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

pw::Result<TlsContext> CreateTlsContext(const std::string& certificate,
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
  if (wolfSSL_CTX_use_certificate_chain_file(context.get(), certificate.c_str()) !=
      WOLFSSL_SUCCESS) {
    return configuration_error("server certificate chain");
  }
  if (wolfSSL_CTX_use_PrivateKey_file(context.get(), private_key.c_str(),
                                      WOLFSSL_FILETYPE_PEM) != WOLFSSL_SUCCESS) {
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
  wolfSSL_CTX_set_mode(context.get(), WOLFSSL_MODE_ENABLE_PARTIAL_WRITE |
                                      WOLFSSL_MODE_ACCEPT_MOVING_WRITE_BUFFER);
  wolfSSL_CTX_set_verify(context.get(),
                     WOLFSSL_VERIFY_PEER | WOLFSSL_VERIFY_FAIL_IF_NO_PEER_CERT,
                     nullptr);
  return context;
}

pw::Result<int> CreateListener(const std::string& bind_address,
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

struct GatewayStartup {
  GatewayAcl acl;
  TlsContext tls_context;
  int listener{-1};
};

pw::Result<GatewayStartup> InitializeGateway(
    const std::string& certificate, const std::string& private_key,
    const std::string& client_ca, const std::string& acl_path,
    const std::string& staging_dir, const std::string& bind_address,
    const std::string& port, pw::StringBuilder& error) {
  PW_TRY_ASSIGN(GatewayAcl acl, GatewayAcl::Load(acl_path, error));
  g_staging_root = staging_dir;
  PW_TRY(PrepareStagingRoot(g_staging_root, error));
  if (acl.size() == 0) {
    PW_LOG_WARN(
        "event=acl_empty detail=every client dispatch is denied; pass --acl "
        "FILE");
  }
  PW_TRY_ASSIGN(TlsContext tls_context,
                CreateTlsContext(certificate, private_key, client_ca, error));
  PW_TRY_ASSIGN(const int listener, CreateListener(bind_address, port, error));
  return GatewayStartup{std::move(acl), std::move(tls_context), listener};
}

struct GatewayCliOptions {
  std::string certificate;
  std::string private_key;
  std::string client_ca;
  std::string bind_address = "*";
  std::string port = "8443";
  std::string acl_path;
  std::string staging_dir = "/var/lib/mcubridge-gateway";
  bool show_help = false;
};

pw::Result<GatewayCliOptions> ParseCliOptions(int argc, char** argv) {
  GatewayCliOptions options;
  static constexpr option kLongOptions[] = {
      {"cert", required_argument, nullptr, 'c'},
      {"key", required_argument, nullptr, 'k'},
      {"client-ca", required_argument, nullptr, 'a'},
      {"bind", required_argument, nullptr, 'b'},
      {"port", required_argument, nullptr, 'p'},
      {"acl", required_argument, nullptr, 'l'},
      {"staging-dir", required_argument, nullptr, 's'},
      {"help", no_argument, nullptr, 'h'},
      {nullptr, 0, nullptr, 0},
  };
  optind = 1;
  opterr = 0;
  int opt = 0;
  while ((opt = getopt_long(argc, argv, "h", kLongOptions, nullptr)) != -1) {
    switch (opt) {
      case 'c':
        options.certificate = optarg;
        break;
      case 'k':
        options.private_key = optarg;
        break;
      case 'a':
        options.client_ca = optarg;
        break;
      case 'b':
        options.bind_address = optarg;
        break;
      case 'p':
        options.port = optarg;
        break;
      case 'l':
        options.acl_path = optarg;
        break;
      case 's':
        options.staging_dir = optarg;
        break;
      case 'h':
        options.show_help = true;
        return options;
      default:
        return pw::Status::InvalidArgument();
    }
  }
  if (optind != argc) return pw::Status::InvalidArgument();
  return options;
}

void ReapTasks(std::vector<std::unique_ptr<SessionTask>>& tasks) {
  auto it = tasks.begin();
  while (it != tasks.end()) {
    if ((*it)->done.load()) {
      if ((*it)->worker.joinable()) (*it)->worker.join();
      it = tasks.erase(it);
    } else {
      ++it;
    }
  }
}
}  // namespace

int main(int argc, char** argv) {
  pw::log_basic::SetOutput(WriteGatewayLog);
  constexpr std::string_view kUsage =
      "usage: mcubridge-gateway-cpp --cert FILE --key FILE "
      "--client-ca FILE [--acl FILE] [--staging-dir DIR] [--bind ADDRESS] "
      "[--port PORT]\n";
  auto parsed_cli = ParseCliOptions(argc, argv);
  if (!parsed_cli.ok()) {
    std::cerr << kUsage;
    return 2;
  }
  const GatewayCliOptions& cli = *parsed_cli;
  if (cli.show_help) {
    std::cout << kUsage;
    return 0;
  }
  if (cli.certificate.empty() || cli.private_key.empty() ||
      cli.client_ca.empty()) {
    std::cerr << kUsage;
    return 2;
  }
  WolfSslRuntime wolfssl_runtime;
  if (!wolfssl_runtime.initialized) {
    PW_LOG_CRITICAL("fatal=wolfSSL initialization failed");
    return 1;
  }
  const std::string& bind_address = cli.bind_address;
  const std::string& port = cli.port;
  pw::StringBuffer<256> error;
  auto startup = InitializeGateway(cli.certificate, cli.private_key,
                                   cli.client_ca, cli.acl_path, cli.staging_dir,
                                   bind_address, port, error);
  if (!startup.ok()) {
    PW_LOG_CRITICAL("fatal=%s", error.c_str());
    return 1;
  }
  signal(SIGINT, HandleSignal);
  signal(SIGTERM, HandleSignal);
  signal(SIGPIPE, SIG_IGN);
  DeviceSessionRegistry device_registry;
  ClientSessionRegistry client_registry;
  GatewayMetrics gateway_metrics;
  TelemetrySnapshotStore telemetry_snapshots;
  std::vector<std::unique_ptr<SessionTask>> tasks;
  const int listener = startup->listener;
  PW_LOG_INFO(
      "event=gateway_listening bind=%s port=%s tls=1.3 identity=uri_san",
      bind_address.c_str(), port.c_str());
  while (!g_stopping.load()) {
    ReapTasks(tasks);
    pollfd descriptor{listener, POLLIN, 0};
    const int ready = poll(&descriptor, 1, 500);
    if (ready < 0) {
      if (errno == EINTR) continue;
      PW_LOG_CRITICAL("fatal=listener poll failed");
      break;
    }
    if (ready == 0 || (descriptor.revents & POLLIN) == 0) continue;
    sockaddr_storage peer{};
    socklen_t peer_size = sizeof(peer);
    const int client_fd =
        accept(listener, reinterpret_cast<sockaddr*>(&peer), &peer_size);
    if (client_fd < 0) {
      if (errno == EINTR || errno == EAGAIN) continue;
      PW_LOG_WARN("event=accept_failed errno=%d", errno);
      continue;
    }
    if (tasks.size() >= kMaxSessions) {
      gateway_metrics.client_rejections_total.Increment();
      close(client_fd);
      continue;
    }
    auto task = std::make_unique<SessionTask>(
        client_fd, startup->tls_context.get(), device_registry, client_registry,
        startup->acl, gateway_metrics, telemetry_snapshots);
    SessionTask* task_ptr = task.get();
    task->worker = pw::thread::Thread(pw::thread::stl::Options(),
                                      [task_ptr] { task_ptr->Run(); });
    tasks.push_back(std::move(task));
  }
  close(listener);
  for (auto& task : tasks) {
    task->Stop();
  }
  for (auto& task : tasks)
    if (task->worker.joinable()) task->worker.join();
  PW_LOG_INFO("event=gateway_stopped");
  return 0;
}
