#include "services/DataStore.h"

#include <pw_span/span.h>

#include <algorithm>
#include <string_view>

#include "Bridge.h"
#include "pb_encode.h"

#if BRIDGE_ENABLE_DATASTORE

namespace {

struct DataStoreValueContext {
  const uint8_t* data;
  size_t size;
};

bool encodeDataStoreValue(pb_ostream_t* stream, const pb_field_t* field,
                          void* const* arg) {
  const auto* context = static_cast<const DataStoreValueContext*>(*arg);
  if (context == nullptr || context->size == 0U) return true;
  return pb_encode_tag_for_field(stream, field) &&
         pb_encode_string(stream, context->data, context->size);
}

}  // namespace

void DataStoreClass::set(std::string_view key, pw::span<const uint8_t> value) {
  if (!Bridge.isRpcTxReady()) {
    Bridge.emitStatus(pw::Status::Unavailable());
    return;
  }
  rpc_pb_DatastorePut p = rpc_pb_DatastorePut_init_default;
  bridge::pb::copy_string(p.key, sizeof(p.key), key);

  // Nanopb's static 64-byte array would duplicate the caller's value on the
  // AVR stack. The RPC client encodes the request synchronously in Put(), so
  // this bounded view remains valid for the complete callback invocation.
  DataStoreValueContext context{
      value.data(),
      std::min(value.size(), static_cast<size_t>(rpc::MAX_PAYLOAD_SIZE))};
  p.value.funcs.encode = &encodeDataStoreValue;
  p.value.arg = &context;
  (void)Bridge.dataStoreClient().Put(
      p, nullptr, [](pw::Status status) { Bridge.emitStatus(status); });
}

void DataStoreClass::get(std::string_view key,
                         typename DataStoreClass::GetHandler&& handler) {
  if (_get_call.active() || !Bridge.isRpcTxReady()) {
    Bridge.emitStatus(_get_call.active() ? pw::Status::ResourceExhausted()
                                         : pw::Status::Unavailable());
    return;
  }

  rpc_pb_DatastoreGet p = rpc_pb_DatastoreGet_init_default;
  bridge::pb::copy_string(p.key, sizeof(p.key), key);

  _pending_get_handler = static_cast<decltype(handler)&&>(handler);
  _get_call = Bridge.dataStoreClient().Get(
      p,
      [](const rpc_pb_DatastoreGetResponse& resp, pw::Status status) {
        DataStore._onResponse(resp, status);
      },
      [](pw::Status status) { DataStore._onError(status); });
}

void DataStoreClass::_onResponse(const rpc_pb_DatastoreGetResponse& msg,
                                 pw::Status status) {
  if (!status.ok()) {
    _onError(status);
    return;
  }
  if (_pending_get_handler != nullptr) {
    GetHandler handler =
        static_cast<decltype(_pending_get_handler)&&>(_pending_get_handler);
    _pending_get_handler = {};
    handler(std::string_view(),
            pw::span<const uint8_t>(msg.value.bytes, msg.value.size));
  }
}

void DataStoreClass::_onError(pw::Status status) {
  _pending_get_handler = {};
  Bridge.emitStatus(status);
}

DataStoreType DataStore;

#endif
