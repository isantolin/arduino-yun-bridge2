# Upstream pw_transfer integration (AVR Mega 2560, ESP32-S3 Nano ESP32)

> **Current status:** SAMD21 is an ARM Cortex-M0+ toolchain-only platform. Its former Arduino/Renode firmware path is paused; this document's SAMD21-specific sections are historical until Pigweed upstream provides the required hardware APIs.

McuBridge uses upstream Pigweed `pw_transfer` through the existing `pw_rpc` / HDLC channel as its sole content-transfer architecture on the currently supported firmware targets (`arduino:avr:mega` and `esp32:esp32:nano_nora`). The transfer thread, service, and client are active on those targets; there is no fallback transfer protocol. No EEPROM application-storage handler is registered on any target. SAMD21 is not a firmware target until the required hardware APIs are available upstream. The legacy `FileSystemService.Read` Nanopb stream has been removed from the schema, firmware, and host tests.

## Runtime ownership

- `BridgeClass` owns one `pw::transfer::Thread<1, 1>`.
- The transfer thread uses a 64-byte chunk buffer and an `RX_BUFFER_SIZE` encode buffer (128 bytes on AVR, 512 bytes on 32-bit targets), satisfying upstream's requirement that the encode buffer exceed the chunk buffer and cover the configured frame size.
- The Python protocol generator registers the upstream `pw.transfer.Transfer` descriptor from Pigweed's `pw_transfer.transfer_pb2`, so the daemon RPC client can resolve `Read`, `Write`, and `GetResourceStatus`.
- `SerialTransport` lazily owns one `pw_transfer.Manager` for that RPC channel. Its `transfer_read()` and `transfer_write()` methods run the blocking Manager calls in worker threads and serialize them with one asyncio lock; the Manager's 64-byte chunk cap matches the MCU staging buffer.
- The daemon does not expose path-based MCU storage. All `mcu/*` paths are rejected; non-MCU paths use the MPU's local filesystem and file-transfer service.
- The same thread is shared by `Bridge.transferService()` and `Bridge.transferClient()`.
- `Bridge.process()` polls the thread with a bounded event budget (`_transfer_thread.Poll(2)`) after receiving serial/HDLC packets.
- Applications must not create another transfer thread or call `Poll()` themselves.
- The cooperative role arbiter permits one active transfer role at a time. Client and server transfers can be reused sequentially, not simultaneously.
- Host regression coverage starts `Bridge.transferClient().Read(1U, ...)` against the Gateway's real resource ID twice in sequence. Each operation is polled through the existing `Bridge.process()` path, cancelled, and checked for its completion callback. This validates start/cancel and reuse of the shared cooperative transfer role; it does not claim payload exchange against a live Gateway. No second transfer thread or test-only production worker is introduced.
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
- **Reconnect and transfer recovery:** an interrupted transfer is terminated with its session. Callers must start a new upstream transfer from the intended application-defined offset; the protocol does not promise transactional semantics for arbitrary application handlers.
- **Regression coverage in PR #169 (merged):** daemon tests cover repeated cancellation of MCU transfer reads/writes, worker failure after caller cancellation, lock retention until worker exit, Manager lifecycle ordering, and draining active workers during `SerialTransport.stop()`. Gateway TLS integration and Fleet Mesh cover bounded file transfers, disconnect/reconnect cleanup, and MCU-to-Linux uploads. These tests do not replace physical UART/HDLC validation.

**Validation status:** PR #169 was merged after its CI completed successfully. The physical Mega harness is integrated but has not yet been run against the user's physical board. Real power removal/reboot recovery remains a separate hardware acceptance test.

## Registering an application resource

No persistent storage resource is registered automatically on AVR. The EEPROM boot epoch described by ADR-0005 is private security state and is not reachable through `pw_transfer`. Applications can register their own transfer handlers, provided handlers and backing streams have static or otherwise transfer-long lifetime. For example, a read-only in-memory resource can be registered after `Bridge.begin()`:

```cpp
#include <array>
#include <pw_bytes/span.h>
#include <pw_stream/memory_stream.h>
#include <pw_transfer/handler.h>

namespace {
constexpr uint32_t kResourceId = 0x1001;
std::array<pw::ByteSpan::element_type, 32> resource_bytes{};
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
- **AVR persistent storage:** no application EEPROM handler or persistent MCU storage resource is registered. The boot epoch remains private to the link-security implementation ([ADR-0005](decisions/0005-mcu-contributed-handshake-nonce.md)); it is not an application data path.
- **MCU → Linux uploads (ADR-0007, E6; AVR and ESP32-S3):** `FileSystem.upload(path, data)` exposes `data` read-only on the MCU resource `FILE_UPLOAD_RESOURCE_ID` (`0x55504C44`) and calls `FileSystemService.Upload{path, size}`. The daemon validates the path and `file_write_max_bytes`, reads the resource with its MCU `pw_transfer` client in a separate task (the serial read loop must keep feeding transfer packets), checks the size, stores the file under `file_system_root` with the quota, and completes the call with a status (`OK`, `PERMISSION_DENIED`, `OUT_OF_RANGE`, `DATA_LOSS`, `RESOURCE_EXHAUSTED`, `UNAVAILABLE`). The sketch buffer must stay valid until `FileSystem.uploadPending()` is false; one upload runs at a time. It costs about 120 bytes of static SRAM on the Mega.
- **MCU FileSystemService Operations (ADR-0008):** The transitional unary `FileSystemService.Write` RPC, `message FileWrite`, `FileSystem.write()`, and unused MCU SD-card HAL hooks (`writeFile`, `readFileChunk`) have been retired. MCU → Linux file writes operate exclusively through `FileSystem.upload()` (`FileSystemService.Upload` + `pw_transfer` resource `0x55504C44`). `FileSystemService.Remove` remains for unlinking files within the safe MPU root, and `Bridge.transferClient()` is retained alongside `Bridge.transferService()` (validated by `pw_transfer_compile.ino`).

## Validation and release gates

- The port's upstream `pw_rpc`/`pw_transfer` foundation includes [PR #8](https://github.com/isantolin/avr_pigweed_port/pull/8), [PR #10](https://github.com/isantolin/avr_pigweed_port/pull/10), [PR #11](https://github.com/isantolin/avr_pigweed_port/pull/11), and [PR #12](https://github.com/isantolin/avr_pigweed_port/pull/12), merged as `026c5f6b4350e75641bc125d2098e53c7e2d317f`. The repository's current submodule pin is `4a31530676019818d46e3d7dc434447bf37964a7`, which carries AVR and ESP32-S3 Bazel/Arduino integration and stack watermark instrumentation. Both CRC32 CI configurations passed in PR #10; the Bridge PR's final-head matrix remains a separate release gate.
- CI compiles both BridgeControl and a dedicated `pw_transfer` API sketch across the supported boards (default build, `pw_transfer` always enabled). The host integration suite also starts and cancels the MCU-side `Client.Read` operation on the single cooperative transfer thread.
- The former three-node Fleet Mesh scenario included a Renode SAMD21 node and is paused with SAMD21 firmware support. Active firmware validation currently covers AVR Mega 2560 (`simavr`) and ESP32-S3 Nano ESP32 (`QEMU`); this does not replace a physical UART/HDLC test.
- Fleet Mesh validates bounded upstream `pw_transfer` behavior, daemon reconnect, and MCU-to-Linux file upload. No test overwrites or exposes the AVR EEPROM application area. Physical UART/HDLC acceptance remains a separate hardware gate.
- The port CI exercises upstream transfer reads/writes, retries, cancellation, timeout, bounded-queue saturation, and sequential role reuse under `simavr`.
- The complete Bridge firmware's Flash, static SRAM, and runtime stack watermark are measured from compiled artifacts and hardware emulation across all three target architectures (`simavr-logs`, `renode-logs`, and `qemu-logs`). Standalone port measurements are not a substitute.
- Hardware UART/HDLC transfer against a live MPU remains a separate release gate.

The MCU `FileSystemService.Read` stream, the transitional unary `FileSystemService.Write` RPC ([ADR-0008](decisions/0008-retire-unary-filesystem-write.md)), and the legacy `CloudBridge` / `LocalBridge` gRPC contracts have been removed. The current file-transfer boundaries are:

- Cloud ↔ Linux staging is orchestrated by the daemon's `FileTransferService` RPC (`PushToLinux` / `FetchFromLinux`), which transfers data through the C++ Gateway's upstream `pw_transfer::TransferService` resources.
- MCU → Linux uploads use E6 across AVR and ESP32-S3: `FileSystemService.Upload` announces the transfer, the daemon reads the MCU's `FILE_UPLOAD_RESOURCE_ID` through its upstream `pw_transfer` client, and the MPU stores the validated file under `file_system_root`.
- AVR EEPROM is not exposed through `pw_transfer`; only the private ADR-0005 boot epoch remains.
- `FileSystemService.Remove` remains as the administrative unlink operation under `file_system_root`; it is not a content-transfer protocol. `Bridge.transferClient()` remains available for outgoing MCU `pw_transfer` operations.

The Python daemon owns the edge MPU filesystem, and the standalone C++ service in `mcubridge-gateway-cpp` (ADR-0003) is the sole central Gateway implementation using upstream `pw::rpc::Server`, `pw::transfer::TransferService`, `pw_hdlc`, and mutually authenticated TLS 1.3 with SPIFFE URI-SAN identity extraction. Production distribution of `mcubridge-gateway-cpp` uses the Bazel `gateway_dist_tar` and `mcubridge-gateway-image` targets, the hardened multi-stage OCI `mcubridge-gateway-cpp/Dockerfile`, and the sandboxed Linux `systemd` service under `mcubridge-gateway-cpp/deploy/`. All host, clang-tidy, emulator, and 32-bit firmware CI scripts share the single cooperative `pw_transfer`/`pw_log` staging helper `stage_cooperative_pw_transfer()` in `tools/ci/arduino_toolchains.sh`. Physical UART/HDLC testing is provided by `tools/hardware/test_mega_physical_e2e.py` and the opt-in `tox -e mega-hardware -- --port /dev/ttyACM0` target. The runner compiles and flashes `MeshFullServices.ino` to an Arduino Mega 2560, authenticates a live LinkSync exchange over the real serial port, starts the daemon and Gateway, verifies RPC/service operations, checks a tokenized `pw_log` marker is received and detokenized, verifies the MCU file upload, and audits Gateway `pw_metric` counters. Use `--no-upload` to test a board already flashed with the current sketch. This is an opt-in lab harness and is not run by generic CI; it requires a physical Mega, an available serial port, Arduino CLI/core, and a built Gateway.

## Cancellation and session-lifecycle guarantees

The daemon and serial transport treat cancellation as a resource-lifecycle boundary, not as permission to abandon background work:

- Blocking pyserial operations run through shielded worker tasks. If the asyncio caller is cancelled, the transport drains the executor worker before propagating cancellation; a serial-open worker that completes during cancellation retains its handle so the session finalizer can close it.
- RPC packet-writer tasks are cancelled and awaited during reset. The transport closes the RPC output gate before draining writers, so callbacks arriving late from Pigweed workers cannot enqueue packets into a disconnected or stopped session.
- Serial disconnect, connect_and_run() finalization, and stop() all use the same reset/drain path. stop() does not return until active pw_transfer worker operations have completed and the transfer Manager has been reset.
- Daemon fallback background tasks created outside the TaskGroup are cancelled and awaited during runtime shutdown; they cannot outlive the runtime cleanup sequence.
- Regression tests cover repeated cancellation while a blocking serial read is active, RPC writer draining and rejection of late output, and fallback daemon task draining. These are host-level lifecycle tests; they do not certify physical UART/HDLC behavior or EEPROM boot-epoch power-cycle semantics.


## Estado de aceptación física tras PR #169

PR #169 está mergeado y su CI terminó en verde. La cobertura automatizada de cancelación, drenaje de workers, `pw_log` y el runner del harness quedó integrada. No se ha afirmado que el harness haya sido ejecutado sobre una placa física: la aceptación UART/HDLC en un Arduino Mega continúa pendiente. La EEPROM solo conserva el estado privado de boot epoch de ADR-0005; el harness no la sobrescribe.
