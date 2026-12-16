#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <unistd.h>

#include <CLI/CLI.hpp>
#include <atomic>
#include <cerrno>
#include <iostream>
#include <memory>
#include <string>
#include <string_view>
#include <utility>

#define PW_LOG_MODULE_NAME "GW"

#include "gateway_core.h"
#include "gateway_sessions.h"
#include "gateway_transport.h"
#include "pw_assert/check.h"
#include "pw_containers/vector.h"
#include "pw_log/log.h"
#include "pw_log_basic/log_basic.h"
#include "pw_result/result.h"
#include "pw_status/try.h"
#include "pw_string/string_builder.h"
#include "pw_thread/thread.h"
#include "pw_thread_stl/options.h"

namespace {
using namespace mcubridge::gateway::core;
using namespace mcubridge::gateway::sessions;
using namespace mcubridge::gateway::transport;

std::atomic<bool> g_stopping{false};

void HandleSignal(int) { g_stopping.store(true); }

struct GatewayStartup {
  GatewayAcl acl;
  TlsContext tls_context;
  int listener{-1};
};

struct GatewayCliOptions {
  std::string certificate;
  std::string private_key;
  std::string client_ca;
  std::string bind_address = "*";
  std::string port = "8443";
  std::string acl_path;
  std::string staging_dir = "/var/lib/mcubridge-gateway";
};

pw::Result<GatewayStartup> InitializeGateway(const GatewayCliOptions& cli,
                                             pw::StringBuilder& error) {
  PW_TRY_ASSIGN(GatewayAcl acl, GatewayAcl::Load(cli.acl_path, error));
  SetStagingRoot(cli.staging_dir);
  PW_TRY(PrepareStagingRoot(cli.staging_dir, error));
  if (acl.size() == 0) {
    PW_LOG_WARN(
        "event=acl_empty detail=every client dispatch is denied; pass --acl "
        "FILE");
  }
  PW_TRY_ASSIGN(TlsContext tls_context,
                CreateTlsContext(cli.certificate, cli.private_key,
                                 cli.client_ca, error));
  PW_TRY_ASSIGN(const int listener,
                CreateListener(cli.bind_address, cli.port, error));
  return GatewayStartup{std::move(acl), std::move(tls_context), listener};
}
}  // namespace

int main(int argc, char** argv) {
  pw::log_basic::SetOutput(WriteGatewayLog);
  constexpr std::string_view kUsage =
      "usage: mcubridge-gateway-cpp --cert FILE --key FILE "
      "--client-ca FILE [--acl FILE] [--staging-dir DIR] [--bind ADDRESS] "
      "[--port PORT]";

  GatewayCliOptions cli;
  CLI::App app{"", "mcubridge-gateway-cpp"};
  app.usage(std::string(kUsage));
  app.add_option("--cert", cli.certificate, "Server TLS certificate chain")
      ->required();
  app.add_option("--key", cli.private_key, "Server TLS private key")
      ->required();
  app.add_option("--client-ca", cli.client_ca, "Client CA certificate bundle")
      ->required();
  app.add_option("--bind", cli.bind_address, "Bind address");
  app.add_option("--port", cli.port, "Listen port");
  app.add_option("--acl", cli.acl_path, "Gateway ACL file");
  app.add_option("--staging-dir", cli.staging_dir, "Staging directory");

  try {
    app.parse(argc, argv);
  } catch (const CLI::CallForHelp&) {
    std::cout << app.help();
    return 0;
  } catch (const CLI::ParseError& e) {
    std::cerr << kUsage << "\n" << e.what() << "\n";
    return 2;
  }

  WolfSslRuntime wolfssl_runtime;
  if (!wolfssl_runtime.initialized) {
    PW_LOG_CRITICAL("fatal=wolfSSL initialization failed");
    return 1;
  }
  pw::StringBuffer<256> error;
  auto startup = InitializeGateway(cli, error);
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
  pw::Vector<std::unique_ptr<SessionTask>, kMaxSessions> tasks;
  const int listener = startup->listener;
  PW_DCHECK(listener >= 0);
  PW_DCHECK(startup->tls_context.get() != nullptr);

  PW_LOG_INFO(
      "event=gateway_listening bind=%s port=%s tls=1.3 identity=uri_san",
      cli.bind_address.c_str(), cli.port.c_str());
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
  for (auto& task : tasks) {
    if (task->worker.joinable()) task->worker.join();
  }
  PW_LOG_INFO("event=gateway_stopped");
  return 0;
}
