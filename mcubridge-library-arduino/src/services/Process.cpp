#include "services/Process.h"

#include <pw_span/span.h>

#include <algorithm>
#include <string_view>

#include "Bridge.h"

#if BRIDGE_ENABLE_PROCESS

namespace {

constexpr int32_t kProcessInvalidPid = -1;

}  // namespace

void ProcessClass::runAsync(
    std::string_view cmd, pw::span<const std::string_view> args,
    typename ProcessClass::ProcessRunHandler&& handler) {
  if (Process._run_call.active()) {
    Bridge.emitStatus(pw::Status::ResourceExhausted());
    if (handler != nullptr) handler(kProcessInvalidPid);
    return;
  }

  rpc_pb_ProcessRunAsync p = rpc_pb_ProcessRunAsync_init_default;
  size_t total_length = cmd.size();
  bool ok = total_length <= rpc::MAX_PAYLOAD_SIZE;
  for (const auto& arg : args) {
    if (!ok) break;
    if (total_length >= rpc::MAX_PAYLOAD_SIZE ||
        arg.size() > rpc::MAX_PAYLOAD_SIZE - total_length - 1U) {
      ok = false;
      break;
    }
    total_length += 1U + arg.size();
  }

  if (!ok) {
    Bridge.emitStatus(pw::Status::InvalidArgument());
    if (handler != nullptr) handler(kProcessInvalidPid);
    return;
  }

  // Assemble directly in Nanopb's final field, avoiding a second command
  // buffer on the stack. Preserve the 64-byte input limit and the 60-byte
  // encoded-field truncation behavior.
  constexpr size_t kCommandFieldCapacity = sizeof(p.command) - 1U;
  size_t written = 0U;
  const auto appendPrefix = [&](std::string_view part) {
    const size_t count = std::min(part.size(), kCommandFieldCapacity - written);
    if (count != 0U) {
      std::copy_n(part.data(), count, p.command + written);
      written += count;
    }
  };
  appendPrefix(cmd);
  for (const auto& arg : args) {
    appendPrefix(" ");
    appendPrefix(arg);
  }
  p.command[written] = '\0';

  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    if (handler != nullptr) handler(kProcessInvalidPid);
    return;
  }
  Process._pending_run_handler = static_cast<decltype(handler)&&>(handler);
  Process._run_call = Bridge.processClient().RunAsync(
      p,
      [](const rpc_pb_ProcessRunAsyncResponse& resp, pw::Status status) {
        Process._onRunAsyncResponse(resp, status);
      },
      [](pw::Status status) { Process._onRunAsyncError(status); });
}

void ProcessClass::poll(int32_t pid,
                        typename ProcessClass::ProcessPollHandler&& handler) {
  if (pid <= 0) {
    Bridge.emitStatus(pw::Status::InvalidArgument());
    if (handler != nullptr) {
      handler(pw::Status::InvalidArgument(), 0U, {}, {});
    }
    return;
  }
  if (_poll_call.active()) {
    Bridge.emitStatus(pw::Status::ResourceExhausted());
    if (handler != nullptr) {
      handler(pw::Status::ResourceExhausted(), 0U, {}, {});
    }
    return;
  }

  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    if (handler != nullptr) {
      handler(pw::Status::Unavailable(), 0U, {}, {});
    }
    return;
  }

  rpc_pb_ProcessPoll p = rpc_pb_ProcessPoll_init_default;
  p.pid = static_cast<uint32_t>(pid);

  _pending_poll_handler = static_cast<decltype(handler)&&>(handler);
  _poll_call = Bridge.processClient().Poll(
      p,
      [](const rpc_pb_ProcessPollResponse& resp, pw::Status status) {
        Process._onPollResponse(resp, status);
      },
      [](pw::Status status) { Process._onPollError(status); });
}

void ProcessClass::kill(int32_t pid) {
  if (pid <= 0) {
    Bridge.emitStatus(pw::Status::InvalidArgument());
    return;
  }
  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    return;
  }
  rpc_pb_ProcessKill p = rpc_pb_ProcessKill_init_default;
  p.pid = static_cast<uint32_t>(pid);

  (void)Bridge.processClient().Kill(
      p, nullptr, [](pw::Status status) { Bridge.emitStatus(status); });
}

void ProcessClass::_onRunAsyncResponse(
    const rpc_pb_ProcessRunAsyncResponse& msg, pw::Status status) {
  if (!status.ok()) {
    _onRunAsyncError(status);
    return;
  }
  if (_pending_run_handler != nullptr) {
    ProcessRunHandler handler =
        static_cast<decltype(_pending_run_handler)&&>(_pending_run_handler);
    _pending_run_handler = {};
    handler(static_cast<int32_t>(msg.pid));
  }
}

void ProcessClass::_onRunAsyncError(pw::Status status) {
  Bridge.emitStatus(status);
  if (_pending_run_handler != nullptr) {
    ProcessRunHandler handler =
        static_cast<decltype(_pending_run_handler)&&>(_pending_run_handler);
    _pending_run_handler = {};
    handler(kProcessInvalidPid);
  }
}

void ProcessClass::_onPollResponse(const rpc_pb_ProcessPollResponse& msg,
                                   pw::Status status) {
  if (!status.ok()) {
    _onPollError(status);
    return;
  }
  if (_pending_poll_handler != nullptr) {
    ProcessPollHandler handler =
        static_cast<decltype(_pending_poll_handler)&&>(_pending_poll_handler);
    _pending_poll_handler = {};
    constexpr uint32_t kMaxPwStatusCode = 16U;
    const pw::Status poll_status =
        msg.status <= kMaxPwStatusCode
            ? pw::Status(static_cast<pw::Status::Code>(msg.status))
            : pw::Status::Unknown();
    handler(
        poll_status, msg.exit_code,
        pw::span<const uint8_t>(msg.stdout_data.bytes, msg.stdout_data.size),
        pw::span<const uint8_t>(msg.stderr_data.bytes, msg.stderr_data.size));
  }
}

void ProcessClass::_onPollError(pw::Status status) {
  Bridge.emitStatus(status);
  if (_pending_poll_handler != nullptr) {
    ProcessPollHandler handler =
        static_cast<decltype(_pending_poll_handler)&&>(_pending_poll_handler);
    _pending_poll_handler = {};
    handler(status, 0U, {}, {});
  }
}

void ProcessClass::reset() {
  _run_call = {};
  _poll_call = {};
  _pending_run_handler = {};
  _pending_poll_handler = {};
}

ProcessType Process;

#endif
