#ifndef SERVICES_MAILBOX_H
#define SERVICES_MAILBOX_H

#ifndef ETL_FORCE_STD_INITIALIZER_LIST
#define ETL_FORCE_STD_INITIALIZER_LIST
#endif

#include <pw_function/function.h>
#include <pw_containers/inline_queue.h>
#include <pw_containers/vector.h>
#include <pw_span/span.h>

#include "Bridge.h"
#include "config/bridge_config.h"
#include "protocol/mcu_wire.pb.h"

#ifndef MAILBOX_QUEUE_CAPACITY
#define MAILBOX_QUEUE_CAPACITY bridge::config::MAX_MAILBOX_QUEUE_SIZE
#endif

class MailboxClass : public bridge::BridgeObserver {
 public:
  using MessageCallback =
      pw::InlineFunction<void(pw::span<const uint8_t>), 2U * sizeof(void*)>;
  using AvailableCallback =
      pw::InlineFunction<void(uint32_t), 2U * sizeof(void*)>;
  using MailboxBuffer = pw::Vector<uint8_t, rpc::MAX_PAYLOAD_SIZE>;

  MailboxClass();
  static void push(pw::span<const uint8_t> data);
  static bool requestRead();
  static bool requestAvailable();
  static void signalProcessed(uint32_t message_id);

  static void registerMessageCallback(MessageCallback&& cb) {
    _message_callback = static_cast<decltype(cb)&&>(cb);
  }
  static void registerAvailableCallback(AvailableCallback&& cb) {
    _available_callback = static_cast<decltype(cb)&&>(cb);
  }

  static void _onReadResponse(const rpc_pb_MailboxReadResponse& msg,
                              pw::Status status = pw::OkStatus());
  static void _onAvailableResponse(const rpc_pb_MailboxAvailableResponse& msg,
                                   pw::Status status = pw::OkStatus());

  static void _enqueue(pw::span<const uint8_t> data);

  static void process();
  void onLost() override;

 private:
  static pw::rpc::NanopbUnaryReceiver<rpc_pb_Empty> _push_call;
  static pw::rpc::NanopbUnaryReceiver<rpc_pb_MailboxReadResponse> _read_call;
  static pw::rpc::NanopbUnaryReceiver<rpc_pb_MailboxAvailableResponse>
      _avail_call;
  static MessageCallback _message_callback;
  static AvailableCallback _available_callback;
  static pw::InlineQueue<MailboxBuffer, MAILBOX_QUEUE_CAPACITY> _queue;
};

using MailboxType = MailboxClass;
extern MailboxType Mailbox;

#endif
