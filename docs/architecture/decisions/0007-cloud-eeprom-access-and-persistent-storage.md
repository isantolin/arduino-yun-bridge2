# ADR-0007: Cloud Authorization and Persistent Linux Storage

- Status: Accepted for cloud authorization and Linux persistence; EEPROM-access decision superseded by [ADR-0009](0009-retire-eeprom-transfer-resource.md).
- Date: 2026-11-16
- Decision owners: Repository maintainer
- Amends: [ADR-0004](0004-linux-mpu-storage-ssot.md)

## Context

[ADR-0004](0004-linux-mpu-storage-ssot.md) established the OpenWrt Linux filesystem as the single source of truth for common persistent files. This ADR originally also approved cloud access to the AVR EEPROM through a dedicated `pw_transfer` resource and `EepromService`.

The EEPROM application resource has since been retired. The AVR EEPROM is no longer registered with `pw_transfer`, staged by the Gateway, or exposed through daemon/client RPCs. The final 16 bytes remain reserved for the AVR boot epoch required by [ADR-0005](0005-mcu-contributed-handshake-nonce.md); this internal security state is not application storage.

## Decisions retained

1. **Cloud authorization is deny-by-default.**
   - The daemon enforces `topic_authorization` on cloud-dispatched operations.
   - The Gateway checks, per client identity, which devices and operations they may use; an unlisted pair is rejected.
2. **Linux storage is persistent by default.**
   - `file_system_root` defaults to `/srv/mcubridge/files` (OpenWrt overlay). It is no longer marked volatile.
   - `allow_non_tmp_paths` remains the explicit opt-in for other locations; the default persistent root is accepted without it.
   - Existing installations using the old default `/tmp/yun_files` are migrated by `uci-defaults`; explicit user values are preserved.
   - The overlay is router flash: the default quota is 2 MiB, and LuCI offers mounted SD storage as an alternative and warns about flash wear.

## Superseded decision

The former D1 decision made the AVR EEPROM reachable from the cloud through `EepromService.Read/Write`, Gateway staging resource `0x4D454741`, and MCU `pw_transfer`. That entire application-storage path is retired by ADR-0009:

- no AVR EEPROM `pw_transfer` handler or resource ID;
- no Gateway EEPROM staging file or handler;
- no daemon `EepromService` dispatch or MCU EEPROM synchronization;
- no client SDK read/write methods or LuCI EEPROM permissions.

The boot epoch remains private to the MCU security implementation and is not remotely readable or writable.

## Alternatives considered

- **Keep cloud EEPROM access:** rejected by ADR-0009 because it exposes application memory as an unbounded-purpose hardware resource, increases remote write and wear risk, and creates a platform-specific storage contract.
- **Expose EEPROM through generic `FileTransferService`:** rejected; EEPROM is not a filesystem or a file.
- **Keep Linux storage volatile:** rejected because it contradicts ADR-0004.
- **Use `/var` or `/tmp` with periodic flash sync:** rejected because data can be lost between syncs and the sync still wears flash.

## Consequences

- Deployments must continue to use the Gateway ACL and daemon per-operation permissions for supported cloud RPCs.
- The default storage location and quota remain as defined above.
- Existing clients calling `EepromService` or resource `0x4D454741` receive an unsupported/not-found result after the coordinated firmware, daemon, and Gateway upgrade. Those calls must be removed; no replacement persistent MCU store is provided.
- AVR boot-epoch persistence remains a private security mechanism. Chip erase/reprogramming still requires rotating `serial_shared_secret`, as documented in ADR-0005.

## Implementation history

| Stage | Content | Status |
|---|---|---|
| E1 | This ADR, ADR-0004 update | Retained |
| E2 | Deny-by-default authorization and Gateway ACL | Retained |
| E3 | Persistent `file_system_root`, migration, quota, LuCI | Retained |
| E4 | Gateway staging hardening for Linux file transfers | Retained for file resource 2 |
| E5 | `EepromService` cloud ↔ MCU path | Retired by ADR-0009 |
| E6 | MCU → Linux uploads through upstream `pw_transfer` | Retained |
| E7 | `pw_transfer` on ESP32 | Retained |
| E8 | `pw_transfer` on SAMD21 | Historical; SAMD21 firmware support remains paused |
| E9 | Remove transitional `FileSystemService.Write` and unused MCU SD hooks | Retained via ADR-0008 |

## Related

- [ADR-0004](0004-linux-mpu-storage-ssot.md): storage source of truth.
- [ADR-0005](0005-mcu-contributed-handshake-nonce.md): private AVR EEPROM boot-epoch reservation.
- [ADR-0009](0009-retire-eeprom-transfer-resource.md): removal of EEPROM application transfer.
- [`docs/architecture/pw-transfer-integration.md`](../pw-transfer-integration.md).
