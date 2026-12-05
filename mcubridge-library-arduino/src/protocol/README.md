# Protocol Definitions

The protocol source of truth is the modular proto3 schema under
`tools/protocol/`. Generated C/C++ bindings are Bazel outputs and must not be
edited or checked into this directory.

## Sources

- `config_schema.proto`: protocol options, constants, hardware capabilities,
  and configuration schema.
- `mcu_wire.proto`: MCU messages and MCU RPC services.
- `cloud_gateway.proto`: daemon/cloud-facing messages and services.
- `gateway/gateway_control.proto`: Gateway northbound RPC services.
- `*.options` and `*.pwpb_options`: generator options consumed by Bazel.

## Bazel generation

Pigweed's `pw_protobuf_compiler` rules own `protoc`, Nanopb generation,
Nanopb `pw_rpc` stubs, PWPB bindings, and raw RPC generation. Python protobuf
modules are generated through the Bazel proto graph as well.

Build the canonical MCU and Gateway bindings with:

```sh
bazel build \
  //tools/protocol:config_schema_nanopb \
  //tools/protocol:mcu_wire_nanopb_rpc \
  //tools/protocol:gateway_control_pwpb_rpc \
  //tools/protocol:config_schema_py_proto \
  //tools/protocol:mcu_wire_py_proto \
  //tools/protocol:cloud_gateway_py_proto \
  //tools/protocol:gateway_control_py_proto
```

Firmware and Gateway targets should depend on these generated targets directly.
Do not copy generated files into the source tree or regenerate them through
separate `protoc`/Nanopb shell commands.
