#pragma once

#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>
#include <wolfssl/ssl.h>

#include <array>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <memory>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

#include "gateway/gateway_control.rpc.pwpb.h"
#include "gateway_core.h"
#include "gateway_transport.h"
#include "pw_assert/check.h"
#include "pw_bytes/span.h"
#include "pw_chrono/system_clock.h"
#include "pw_containers/vector.h"
#include "pw_hdlc/decoder.h"
#include "pw_log/log.h"
#include "pw_metric/metric_service_pwpb.h"
#include "pw_result/result.h"
#include "pw_rpc/channel.h"
#include "pw_rpc/client_server.h"
#include "pw_status/status.h"
#include "pw_sync/lock_annotations.h"
#include "pw_sync/mutex.h"
#include "pw_sync/scoped_locker.h"
#include "pw_sync/timed_thread_notification.h"
#include "pw_thread/thread.h"
#include "pw_thread_stl/options.h"
#include "pw_transfer/handler.h"
#include "pw_transfer/transfer.h"
#include "pw_transfer/transfer_thread.h"

namespace mcubridge::gateway::sessions {

using namespace mcubridge::gateway::core;
using namespace mcubridge::gateway::transport;

class GatewaySession;

class DeviceSessionRegistry {
 public:
  pw::Status Register(const std::string& device_id,
                      std::shared_ptr<GatewaySession> session)
      PW_LOCKS_EXCLUDED(mutex_) {
    PW_DCHECK(!device_id.empty());
    PW_DCHECK(session != nullptr);
    pw::ScopedLocker<pw::sync::Mutex> lock(mutex_);
    return sessions_.emplace(device_id, std::move(session)).second
               ? pw::OkStatus()
               : pw::Status::AlreadyExists();
  }
  void Unregister(const std::string& device_id, const GatewaySession* session)
      PW_LOCKS_EXCLUDED(mutex_) {
    PW_DCHECK(!device_id.empty());
    PW_DCHECK(session != nullptr);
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
      : device_id_(device_id), metrics_(metrics), snapshots_(snapshots) {
    PW_DCHECK(!device_id_.empty());
  }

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

inline void LogHandlerRegistrationFailure(std::string_view role,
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
      : stopping_(false),
        socket_(ssl, fd, stopping_),
        peer_role_(peer_role),
        peer_id_(std::move(peer_id)),
        transfer_metrics_(metrics),
        staging_dir_(std::move(staging_dir)),
        log_tx_frames_(log_tx_frames),
        channel_output_(tx_writer_, kRpcHdlcAddress),
        rpc_channels_{pw::rpc::Channel::Create<1>(&channel_output_)},
        rpc_client_server_(rpc_channels_),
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
    transfer_started_at_ = pw::chrono::SystemClock::now();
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
        pw::chrono::SystemClock::now() - transfer_started_at_);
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
  pw::Status ProcessInboundPacket(pw::ConstByteSpan data) {
    return rpc_client_server_.ProcessPacket(data);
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
        2U,
        [this](size_t index) {
          switch (index) {
            case 0U:
              return RegisterTransferHandler(default_transfer_handler_,
                                              default_handler_registered_);
            case 1U:
              return RegisterTransferHandler(file_transfer_handler_,
                                              file_handler_registered_);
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
      if (!socket_.Write(*frame).ok()) {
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
      const pw::Result<pw::ByteSpan> received = socket_.Read(input);
      if (!received.ok()) break;
      for (const std::byte byte : *received) {
        auto frame = decoder_.Process(byte);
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

  std::atomic<bool> stopping_{false};
  TlsStream socket_;
  std::string_view peer_role_;
  std::string peer_id_;
  GatewayMetrics& transfer_metrics_;
  std::filesystem::path staging_dir_;
  bool log_tx_frames_;
  TlsQueueWriter tx_writer_{kTxQueueBytes};
  HdlcChannelOutput channel_output_;
  std::array<pw::rpc::Channel, 1> rpc_channels_;
  pw::rpc::ClientServer rpc_client_server_;
  std::array<std::byte, kTransferChunkBytes> transfer_chunk_{};
  std::array<std::byte, kRpcEncodeBytes> transfer_encode_{};
  pw::transfer::Thread<1, 1> transfer_thread_;
  pw::transfer::TransferService transfer_service_;
  pw::thread::Thread transfer_worker_;
  std::array<std::byte, 64 * 1024> transfer_buffer_{};
  BufferTransferHandler default_transfer_handler_;
  BoundedFileTransferHandler file_transfer_handler_;
  std::array<std::byte, kHdlcDecodeBytes> decoder_storage_{};
  pw::hdlc::Decoder decoder_;
  uint32_t transfer_session_id_ = 0U;
  pw::chrono::SystemClock::time_point transfer_started_at_{};
  bool transfer_active_ = false;
  std::atomic<bool> default_handler_registered_{false};
  std::atomic<bool> file_handler_registered_{false};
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
        device_id_(std::move(device_id)),
        telemetry_service_(device_id_, metrics_, snapshots),
        edge_control_client_(rpc_client_server_.client(), 1) {}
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
    const uint32_t timeout = ResolveDispatchTimeoutMs(request.timeout_ms);
    // Zero stays zero: it tells the device to use its own timeout and retries.
    edge_req.timeout_ms = request.timeout_ms == 0U ? 0U : timeout;

    struct DispatchContext {
      explicit DispatchContext(pw::sync::TimedThreadNotification& notification)
          : done(notification) {}
      pw::sync::TimedThreadNotification& done;
      std::atomic<bool> completed{false};
      pw::Status call_status = pw::OkStatus();
      uint32_t status_code = 0;
      std::vector<std::byte> response_payload;
    } ctx(dispatch_done_);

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
    rpc_client_server_.server().RegisterService(telemetry_service_,
                                                transfer_service_);
  }

  void UnregisterRpcServices() override {
    rpc_client_server_.server().UnregisterService(telemetry_service_,
                                                  transfer_service_);
  }

  void OnStopSignal() override { dispatch_done_.release(); }

  DeviceSessionRegistry& registry_;
  GatewayMetrics& metrics_;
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
    static constexpr std::array<StagedOperation, 2> kStagedOperations{{
        {"rpc.pb.FileTransferService/PushToLinux", kFileStagingName, true},
        {"rpc.pb.FileTransferService/FetchFromLinux", kFileStagingName, false},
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
    } else {
      std::error_code ec;
      std::filesystem::remove(device_file, ec);
    }

    const pw::Status status = dispatch_and_log();

    if (staged->to_device) {
      std::error_code ec;
      std::filesystem::remove(device_file, ec);
    } else if (status.ok() &&
               (response.status_code == 0U || response.status_code == 200U)) {
      PW_TRY(StageDeviceFileToClient(target, device_file, client_file));
    } else {
      std::error_code ec;
      std::filesystem::remove(device_file, ec);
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
    rpc_client_server_.server().RegisterService(
        control_service_, transfer_service_, metric_service_);
  }

  void UnregisterRpcServices() override {
    rpc_client_server_.server().UnregisterService(
        control_service_, transfer_service_, metric_service_);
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
    ConfigureKeepalive(client_fd);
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


inline void ReapTasks(
    pw::Vector<std::unique_ptr<SessionTask>, kMaxSessions>& tasks) {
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

}  // namespace mcubridge::gateway::sessions
