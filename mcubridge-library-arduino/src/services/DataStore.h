#ifndef SERVICES_DATASTORE_H
#define SERVICES_DATASTORE_H

#ifndef ETL_FORCE_STD_INITIALIZER_LIST
#define ETL_FORCE_STD_INITIALIZER_LIST
#endif

#include <etl/string_view.h>
#include <pw_function/function.h>
#include <pw_span/span.h>

#include "Bridge.h"
#include "protocol/mcu_wire.pb.h"

class DataStoreClass : public bridge::BridgeObserver {
 public:
  using GetHandler = pw::InlineFunction<
      void(etl::string_view, pw::span<const uint8_t>), 2U * sizeof(void*)>;

  DataStoreClass() = default;
  static void set(etl::string_view key, pw::span<const uint8_t> value);
  void get(etl::string_view key, GetHandler&& handler);

  void _onResponse(const rpc_pb_DatastoreGetResponse& msg,
                   pw::Status status = pw::OkStatus());
  void _onError(pw::Status status);

  void onLost() override {
    _get_call = {};
    _pending_get_handler = {};
  }

 private:
  static_assert(bridge::config::MAX_PENDING_DATASTORE >= 1U);
  pw::rpc::NanopbUnaryReceiver<rpc_pb_DatastoreGetResponse> _get_call{};
  GetHandler _pending_get_handler{};
};

using DataStoreType = DataStoreClass;
extern DataStoreType DataStore;

#endif
