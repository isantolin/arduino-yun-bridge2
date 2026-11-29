# Protocol Definition Layer

This directory contains the **Source of Truth** for the MCU Bridge Protocol.

## Architecture & Layering

The system is designed with a strict layering to separate the wire protocol from the application logic.

### 1. The Protocol Contract & Runtime SSOT (`protocol/protocol.py`)
- **Role:** Protocol Constants and Centralized Single Source of Truth (`PW_SERVICES` & `OPERATIONS`).
- **Content:** Status Codes, Binary Format definitions, Magic Numbers, `PW_SERVICES` (`pw_rpc.descriptors.Services`) built from application, upstream `pw_transfer`, and `pw_metric.proto.MetricService` descriptors, plus the unified immutable `OPERATIONS` (`OperationSpec`) for application dispatch.
- **Origin:** Auto-generated from `tools/protocol/config_schema.proto`, `tools/protocol/mcu_wire.proto`, and `tools/protocol/cloud_gateway.proto` using `tools/protocol/generate.py`.
- **Modification Policy:** **DO NOT EDIT MANUALLY.**

### 2. The Protobuf Runtime & Structures (`mcu_wire_pb2.py`, `config_schema_pb2.py`, `cloud_gateway_pb2.py` & `structures.py`)
- **Role:** Typed Protobuf Bindings and Security/Policy Helpers.
- **Content:** Native `google.protobuf` message classes, binary parsing utilities, and policy validation functions (`is_command_allowed`).
- **Benefit:** Provides compile-time typing, binary parsing, and high-performance serialization via `google.protobuf`.

### 3. The Runtime Configuration (`mcubridge.config.settings`)
- **Role:** Operational State.
- **Content:** Final values loaded from OpenWrt's UCI system (`/etc/config/mcubridge`), Environment Variables, or `mcubridge.protocol.protocol` defaults.
- **Logic:** Validates types, ranges, and sanity of the configuration before the Daemon starts.

## Authoritative Usage

To ensure consistency and avoid "Magic Numbers":
- **Protocol Constants:** Must be imported from `mcubridge.protocol.protocol`.
