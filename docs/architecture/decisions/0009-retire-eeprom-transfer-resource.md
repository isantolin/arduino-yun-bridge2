# ADR-0009: Retire the AVR EEPROM Application Transfer Resource

- Status: Accepted
- Date: 2026-12-05
- Decision owners: Repository maintainer
- Amends: [ADR-0004](0004-linux-mpu-storage-ssot.md) and [ADR-0007](0007-cloud-eeprom-access-and-persistent-storage.md)

## Context

The Bridge previously registered the ATmega2560's application EEPROM as a read/write upstream `pw_transfer` resource (`0x4D454741`). The Gateway mirrored that resource in a per-session staging file and the daemon exposed cloud `EepromService.Read/Write` operations.

This created a platform-specific persistence API, duplicated storage staging, remote write exposure, EEPROM wear, and long cooperative writes on the AVR UART service loop. It was not required for the common file-transfer contract: Linux MPU storage is the persistent source of truth, and MCU-to-Linux uploads already use the upstream `pw_transfer` resource `FILE_UPLOAD_RESOURCE_ID`.

The final 16 bytes of AVR EEPROM are separately reserved by ADR-0005 for the boot epoch used to derive fresh MCU handshake nonces. That private security state is not an application-storage interface.

## Decision

1. Remove the AVR EEPROM read/write handler from Bridge and delete its source/header.
2. Do not register resource ID `0x4D454741` on AVR or Gateway. The retired ID must return the normal upstream unknown-resource result.
3. Remove Gateway EEPROM staging (`eeprom.bin`), daemon `EepromService` dispatch and synchronization methods, client SDK EEPROM methods, and LuCI EEPROM permissions.
4. Remove the EEPROM resource constants and authorization fields from the canonical Protobuf schema. Preserve their published field numbers and names as reserved identifiers; do not reuse them.
5. Keep the upstream Pigweed `pw_transfer` protocol and shared transfer service. Keep the default in-memory and bounded Linux file handlers, and the MCU-to-Linux upload handler. This decision does not disable transfer writes for unrelated registered resources.
6. Keep ADR-0005's private AVR boot-epoch storage. It must not be exposed through RPC, `pw_transfer`, Gateway staging, or client SDK APIs. The Arduino EEPROM core dependency remains only where required by that security implementation and hardware tests.
7. Keep EEPROM hardware capability reporting when it describes physical board capability; it does not imply an application-storage API.

## Consequences

- AVR no longer offers persistent application storage through `pw_transfer`; there is no automatic fallback to SRAM or another medium.
- A client attempting to read or write resource `0x4D454741` receives the normal Pigweed resource-not-found/unsupported response.
- File persistence remains on the Linux MPU through `FileTransferService` and the existing path, quota, and authorization checks.
- The AVR boot epoch remains persistent and private. Erasing/reprogramming EEPROM still resets that security state and requires rotating `serial_shared_secret`, as documented in ADR-0005.
- Mixed-version deployments must upgrade firmware, daemon, Gateway, generated protocol bindings, and clients together. Old clients that call `EepromService` are unsupported after this change.
- The physical Mega acceptance harness no longer overwrites the application EEPROM and no longer requires an EEPROM-overwrite confirmation flag.

## Validation requirements

- Bazel AVR firmware link and the upstream `pw_transfer` compile probe succeed without the EEPROM transfer source.
- Host and Gateway tests prove resources 1 and 2 continue to work and resource `0x4D454741` is not registered.
- Protobuf generation, daemon tests, Gateway TLS integration tests, and client SDK tests pass without `EepromService` or its authorization fields.
- Physical Mega validation covers authenticated LinkSync, RPC, `pw_log`, MCU-to-Linux upload, and Gateway metrics without modifying application EEPROM.
- Security tests continue to validate the ADR-0005 boot epoch and nonce behavior independently of `pw_transfer`.

## Related

- [ADR-0004](0004-linux-mpu-storage-ssot.md): Linux MPU filesystem as common storage source of truth.
- [ADR-0005](0005-mcu-contributed-handshake-nonce.md): private MCU nonce freshness and boot epoch.
- [ADR-0007](0007-cloud-eeprom-access-and-persistent-storage.md): retained cloud authorization and Linux persistence decisions.
- [`docs/architecture/pw-transfer-integration.md`](../pw-transfer-integration.md): unified upstream transfer architecture.
