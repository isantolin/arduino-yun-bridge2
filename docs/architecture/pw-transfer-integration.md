# Upstream pw_transfer integration (AVR Mega 2560, ESP32-S3 Nano ESP32)

> **Current status:** SAMD21 is an ARM Cortex-M0+ toolchain-only platform. Its former Arduino/Renode firmware path is paused; this document's SAMD21-specific sections are historical until Pigweed upstream provides the required hardware APIs.

McuBridge uses upstream Pigweed `pw_transfer` through the existing `pw_rpc` / HDLC channel as its sole file-transfer architecture on the currently supported firmware targets (`arduino:avr:mega` and `esp32:esp32:nano_nora`). The transfer thread, service, and client are active on those targets; there is no fallback transfer protocol. AVR-specific EEPROM handling is a hardware adapter registered on AVR. SAMD21 is not a firmware target until the required hardware APIs are available upstream. The legacy `FileSystemService.Read` Nanopb stream has been removed from the schema, firmware, and host tests.

## Runtime ownership

- `BridgeClass` owns one `pw::transfer::Thread<1, 1>`.
- The transfer thread uses a 64-byte chunk buffer and an `RX_BUFFER_SIZE` encode buffer (128 bytes on AVR, 512 bytes on 32-bit targets), satisfying upstream's requirement that the encode buffer exceed the chunk buffer and cover the configured frame size.
- The Python protocol generator registers the upstream `pw.transfer.Transfer` descriptor from Pigweed's `pw_transfer.transfer_pb2`, so the daemon RPC client can resolve `Read`, `Write`, and `GetResourceStatus`.
- `SerialTransport` lazily owns one `pw_transfer.Manager` for that RPC channel. Its `transfer_read()` and `transfer_write()` methods run the blocking Manager calls in worker threads and serialize them with one asyncio lock; the Manager's 64-byte chunk cap matches the MCU staging buffer.
- The runtime maps the explicit path `mcu/eeprom` to resource `0x4D454741` on AVR. Other `mcu/*` paths are rejected instead of falling back to the removed path-based MCU RPC. Non-`mcu/*` paths continue to use the MPU's local filesystem.
- The same thread is shared by `Bridge.transferService()` and `Bridge.transferClient()`.
- `Bridge.process()` polls the thread with a bounded event budget (`_transfer_thread.Poll(2)`) after receiving serial/HDLC packets.
- Applications must not create another transfer thread or call `Poll()` themselves.
- The cooperative role arbiter permits one active transfer role at a time. Client and server transfers can be reused sequentially, not simultaneously.
- Both currently supported target boards (Arduino Mega 2560 and Arduino Nano ESP32) expose the identical `pw_transfer` service and client API; smaller 2 KiB SRAM AVR boards remain excluded.

The API is available across all supported targets:

```cpp
Bridge.transferService()
Bridge.transferClient()
```

## Cancellation, disconnect, and recovery lifecycle

The transfer protocol is upstream Pigweed `pw_transfer` at every endpoint; cancellation handling below protects the runtime boundaries and does not introduce a second transfer protocol.

- **Daemon serial channel:** the daemon owns one `pw_transfer.Manager` per RPC channel. Blocking Manager operations run in worker threads and are serialized by the channel lock. Cancelling the awaiting coroutine does not stop a blocking Manager call immediately; the runtime shields and drains the worker, and keeps the lock until that worker has exited. This prevents a second transfer from reusing the Manager or cooperative MCU transfer role while the first operation is still active. The Python Manager API used here does not expose a public immediate-abort handle, so disconnect cancellation may wait for the active retry/timeout path to finish.
- **Cloud transfer worker:** cloud `pw_transfer` operations use the same shield-and-drain rule. Caller cancellation is propagated only after the blocking worker exits; the cloud transfer lock remains held for that entire interval. Session teardown cancels and gathers session tasks before resetting the Manager, so a reset cannot race an active worker.
- **Gateway session teardown:** closing a transport stops the socket/writer and terminates the transfer thread. The Gateway reconciles the active-transfer gauge and abort count after joining the thread even when the normal transfer-end callback did not run. Staging data is only published after successful finalization; incomplete writes must not appear as completed files.
- **Reconnect and EEPROM recovery:** an interrupted AVR EEPROM write is non-transactional and can leave a partially programmed image. Treat the whole exposed image as unknown, stage the complete desired image again, and issue a new write from offset 0. A successful recovery requires a complete read-back matching the staged image byte-for-byte; never resume from the last acknowledged chunk.
- **Regression coverage in PR #169 (merged):** daemon tests cover repeated cancellation of MCU transfer reads/writes, worker failure after caller cancellation, lock retention until worker exit, Manager lifecycle ordering, and draining active workers during `SerialTransport.stop()`. The tests also verify that metrics are counted once. Gateway TLS integration and Fleet Mesh emulation cover disconnect/reconnect cleanup, a full 4,080-byte EEPROM roundtrip, daemon interruption, full rewrite and exact read-back. These tests do not prove physical EEPROM power-loss behavior or real UART/HDLC operation.

**Validation status:** PR #169 was merged after its CI completed successfully. The physical Mega harness is integrated but has not yet been run against the user's physical board. Real power removal/reboot recovery remains a separate hardware acceptance test.

## Registering an application resource

On AVR, the EEPROM resource is registered automatically by `Bridge.begin()` as a hardware-specific `pw_transfer` resource. Its stable resource ID is `0x4D454741` and its resource size is 4,080 bytes (the last 16 bytes of the EEPROM hold the link boot epoch, ADR-0005). Applications can still register additional resources, provided handlers and backing streams have static or otherwise transfer-long lifetime. For example, a read-only in-memory resource can be registered after `Bridge.begin()`:

```cpp
#include <etl/array.h>
#include <pw_stream/memory_stream.h>
#include <pw_transfer/handler.h>

namespace {
constexpr uint32_t kResourceId = 0x1001;
etl::array<pw::byte, 32> resource_bytes{};
pw::stream::MemoryReader resource_reader{
    pw::ConstByteSpan(resource_bytes.data(), resource_bytes.size())};
pw::transfer::ReadOnlyHandler resource_handler{
    kResourceId, resource_reader};
}

void setup() {
  Bridge.begin();
  const bool registered =
      Bridge.transferService().RegisterHandler(resource_handler);
  if (!registered) {
    Bridge.enterSafeState();
  }
}

void loop() {
  Bridge.process();
}
```

The transfer service is registered with the upstream `pw_rpc::Server` by Bridge initialization. Applications register resource handlers through `transferService()`. For an outgoing read or write, use `transferClient()` and keep the stream reader/writer and completion callback alive until completion.

## Filesystem transfer boundary and Common Storage Architecture

As formalized in [ADR-0004](decisions/0004-linux-mpu-storage-ssot.md), the OpenWrt Linux MPU filesystem is the unified Single Source of Truth (SSOT) for persistent storage across the McuBridge ecosystem:

- **Cloud <-> Linux Filesystem:** Synchronized using upstream `pw_transfer` staging through `FileTransferService` (`PushToLinux` / `FetchFromLinux`). Legacy unary file streaming messages (`FileRead`, `FileWrite`) are eliminated from the public client contracts.
- **MCU Persisted Data:** The MCU operates in high-speed, deterministic SRAM (`DataStore`) and delegates large or persistent storage to the Linux MPU filesystem to prevent embedded NOR flash wear-out on modern targets (such as ESP32).
- **AVR EEPROM Resource:** The ATmega2560 application registers a built-in upstream `pw_transfer` read/write handler for the internal EEPROM (resource ID `0x4D454741`). The resource covers the first 4,080 bytes; the last 16 bytes are reserved for the link boot epoch ([ADR-0005](decisions/0005-mcu-contributed-handshake-nonce.md)) and are not reachable through the transfer. It is exposed as a fixed-size raw byte resource, not as a filesystem: there are no directories, filenames, or per-file remove operations. It is a chip-specific hardware resource for AVR compatibility, not a cross-architecture storage contract.
  - The stream uses bounded random access and writes with `EEPROM.update`, avoiding physical writes when a byte is unchanged. To keep the UART receive path serviceable while the EEPROM controller performs a byte write, the handler advertises a one-byte write window so each cooperative poll returns to UART and watchdog processing after at most one EEPROM byte operation; reads keep normal chunked transfer behavior.
  - EEPROM writes are not transactional: an interruption can leave a partially updated image, and each cell has finite endurance (nominally 100,000 write/erase cycles).
  - **Recovery rule:** after any failed or interrupted write, treat the entire exposed image as unknown. Do not resume from the last acknowledged chunk and do not report the previous image as intact. Stage the complete desired image again and issue a new `EepromService.Write`; the daemon starts the MCU transfer at offset 0. Consider recovery complete only after the write reports success and a subsequent `EepromService.Read` matches the complete staged image byte-for-byte. The daemon reports failed writes with `success=false`, `bytes_transferred=0`, and an explicit `may be partial` warning.
- **Cloud access to the EEPROM (ADR-0007):** a client stages or retrieves the image through the gateway resource `0x4D454741` (`eeprom.bin`, at most 4,080 bytes) and calls `rpc.pb.EepromService/Read` or `/Write`. The daemon copies the image between that staging slot and the MCU resource with its MCU `pw_transfer` client. Both operations require the `eeprom_read` / `eeprom_write` permissions and a gateway ACL rule. A write starts at offset 0, is not transactional, and with the one-byte window, each write poll may spend up to roughly 3.3 ms programming a changed byte; a full image therefore takes on the order of tens of seconds, depending on EEPROM contents and transfer retry/acknowledgement behavior (Fleet Mesh logs the measured rate).
- **MCU → Linux uploads (ADR-0007, E6; AVR and ESP32-S3):** `FileSystem.upload(path, data)` exposes `data` read-only on the MCU resource `FILE_UPLOAD_RESOURCE_ID` (`0x55504C44`) and calls `FileSystemService.Upload{path, size}`. The daemon validates the path and `file_write_max_bytes`, reads the resource with its MCU `pw_transfer` client in a separate task (the serial read loop must keep feeding transfer packets), checks the size, stores the file under `file_system_root` with the quota, and completes the call with a status (`OK`, `PERMISSION_DENIED`, `OUT_OF_RANGE`, `DATA_LOSS`, `RESOURCE_EXHAUSTED`, `UNAVAILABLE`). The sketch buffer must stay valid until `FileSystem.uploadPending()` is false; one upload runs at a time. It costs about 120 bytes of static SRAM on the Mega.
- **MCU FileSystemService Operations (ADR-0008):** The transitional unary `FileSystemService.Write` RPC, `message FileWrite`, `FileSystem.write()`, and unused MCU SD-card HAL hooks (`writeFile`, `readFileChunk`) have been retired. MCU → Linux file writes operate exclusively through `FileSystem.upload()` (`FileSystemService.Upload` + `pw_transfer` resource `0x55504C44`). `FileSystemService.Remove` remains for unlinking files within the safe MPU root, and `Bridge.transferClient()` is retained alongside `Bridge.transferService()` (validated by `pw_transfer_compile.ino`).

## Validation and release gates

- The port's upstream `pw_rpc`/`pw_transfer` foundation includes [PR #8](https://github.com/isantolin/avr_pigweed_port/pull/8), [PR #10](https://github.com/isantolin/avr_pigweed_port/pull/10), [PR #11](https://github.com/isantolin/avr_pigweed_port/pull/11), and [PR #12](https://github.com/isantolin/avr_pigweed_port/pull/12), merged as `026c5f6b4350e75641bc125d2098e53c7e2d317f`. The repository's current submodule pin is the later `ee9708e34606c0775a433aa003e5006b50c456b0`, which also carries simavr stack-low-water and peak-context diagnostics. Both CRC32 CI configurations passed in PR #10; the Bridge PR's final-head matrix remains a separate release gate.
- CI compiles both BridgeControl and a dedicated `pw_transfer` API sketch across the supported boards (default build, `pw_transfer` always enabled).
- The former three-node Fleet Mesh scenario included a Renode SAMD21 node and is paused with SAMD21 firmware support. Active firmware validation currently covers AVR Mega 2560 (`simavr`) and ESP32-S3 Nano ESP32 (`QEMU`); this does not replace a physical UART/HDLC test.
- The AVR Fleet Mesh path writes and reads back the complete 4,080-byte EEPROM resource, forcibly terminates the daemon during a second in-flight full-image write, reconnects the daemon, and verifies a complete rewrite/read-back. Daemon tests also inject a failed write after partial programming, verify that the operation reports an indeterminate/partial image, then verify that recovery restages and rewrites the complete image from offset 0. This is software/emulation coverage, not a power-loss test on physical EEPROM.
- The port CI exercises upstream transfer reads/writes, retries, cancellation, timeout, bounded-queue saturation, and sequential role reuse under `simavr`.
- The complete Bridge firmware's Flash, static SRAM, and runtime stack watermark are measured from compiled artifacts and hardware emulation across all three target architectures (`simavr-logs`, `renode-logs`, and `qemu-logs`). Standalone port measurements are not a substitute.
- Hardware UART/HDLC transfer against a live MPU remains a separate release gate.

The MCU `FileSystemService.Read` stream, the transitional unary `FileSystemService.Write` RPC ([ADR-0008](decisions/0008-retire-unary-filesystem-write.md)), and the legacy `CloudBridge` / `LocalBridge` gRPC contracts have been removed. The current file-transfer boundaries are:

- Cloud ↔ Linux staging is orchestrated by the daemon's `FileTransferService` RPC (`PushToLinux` / `FetchFromLinux`), which transfers data through the C++ Gateway's upstream `pw_transfer::TransferService` resources.
- MCU → Linux uploads use E6 across AVR and ESP32-S3: `FileSystemService.Upload` announces the transfer, the daemon reads the MCU's `FILE_UPLOAD_RESOURCE_ID` through its upstream `pw_transfer` client, and the MPU stores the validated file under `file_system_root`.
- AVR EEPROM access uses the fixed `0x4D454741` resource and the E5 cloud staging flow.
- `FileSystemService.Remove` remains as the administrative unlink operation under `file_system_root`; it is not a content-transfer protocol. `Bridge.transferClient()` remains available for outgoing MCU `pw_transfer` operations.

The Python daemon owns the edge MPU filesystem, and the standalone C++ service in `mcubridge-gateway-cpp` (ADR-0003) is the sole central Gateway implementation using upstream `pw::rpc::Server`, `pw::transfer::TransferService`, `pw_hdlc`, and mutually authenticated TLS 1.3 with SPIFFE URI-SAN identity extraction. Production distribution of `mcubridge-gateway-cpp` uses the Bazel `gateway_dist_tar` and `mcubridge-gateway-image` targets, the hardened multi-stage OCI `mcubridge-gateway-cpp/Dockerfile`, and the sandboxed Linux `systemd` service under `mcubridge-gateway-cpp/deploy/`. All host, clang-tidy, emulator, and 32-bit firmware CI scripts share the single cooperative `pw_transfer`/`pw_log` staging helper `stage_cooperative_pw_transfer()` in `tools/ci/arduino_toolchains.sh`. Physical UART/HDLC testing is provided by `tools/hardware/test_mega_physical_e2e.py` and the opt-in `tox -e mega-hardware -- --port /dev/ttyACM0 --allow-eeprom-overwrite` target. The explicit flag is mandatory because the test overwrites the full 4,080-byte EEPROM application resource. The runner compiles and flashes `MeshFullServices.ino` to an Arduino Mega 2560, authenticates a live LinkSync exchange over the real serial port, starts the daemon and Gateway, verifies RPC/service operations, checks a tokenized `pw_log` marker is received and detokenized, performs the full 4,080-byte EEPROM `pw_transfer` round-trip, exercises daemon interruption/reconnect followed by a complete EEPROM rewrite/read-back, verifies the MCU file upload, and audits Gateway `pw_metric` counters. Use `--no-upload` to test a board already flashed with the current sketch. This is an opt-in lab harness and is not run by generic CI; it requires a physical Mega, an available serial port, Arduino CLI/core, and a built Gateway. A true board power-loss test remains a manual release gate because the harness cannot control external power.

## Cancellation and session-lifecycle guarantees

The daemon and serial transport treat cancellation as a resource-lifecycle boundary, not as permission to abandon background work:

- Blocking pyserial operations run through shielded worker tasks. If the asyncio caller is cancelled, the transport drains the executor worker before propagating cancellation; a serial-open worker that completes during cancellation retains its handle so the session finalizer can close it.
- RPC packet-writer tasks are cancelled and awaited during reset. The transport closes the RPC output gate before draining writers, so callbacks arriving late from Pigweed workers cannot enqueue packets into a disconnected or stopped session.
- Serial disconnect, connect_and_run() finalization, and stop() all use the same reset/drain path. stop() does not return until active pw_transfer worker operations have completed and the transfer Manager has been reset.
- Daemon fallback background tasks created outside the TaskGroup are cancelled and awaited during runtime shutdown; they cannot outlive the runtime cleanup sequence.
- Regression tests cover repeated cancellation while a blocking serial read is active, RPC writer draining and rejection of late output, and fallback daemon task draining. These are host-level lifecycle tests; they do not certify physical UART/HDLC behavior or EEPROM power-loss semantics.


## Estado de aceptación física tras PR #169

PR #169 está mergeado y su CI terminó en verde. La cobertura automatizada de cancelación, drenaje de workers, `pw_log` y el propio runner del harness quedó integrada. No se ha afirmado que el harness haya sido ejecutado sobre una placa física: la aceptación UART/HDLC en un Arduino Mega y la prueba real de pérdida de alimentación/reinicio de EEPROM continúan pendientes. El runner requiere `--allow-eeprom-overwrite` para modificar el recurso EEPROM completo; no usar ese argumento sin autorización explícita.
