# Pigweed upstream consolidation and firmware resource measurements

## Upstream implementation audit

The production bridge uses Pigweed's upstream `pw_rpc` APIs on the MCU, daemon,
and C++ Gateway. The AVR support repository no longer contains the former
`pw_rpc_avr` dispatcher; its README and CI audit identify upstream
`pw_rpc::Server`, `pw_rpc::Client`, and `pw_hdlc::RpcChannelOutput` as the
implementation. The bridge uses the generated Nanopb service classes and
Python's `pw_rpc.descriptors.Services` rather than a parallel service/method
registry.

`pw_transfer` is also upstream. The repository is already pinned to
`third_party/avr_pigweed_port` commit
`3d783389807c13271a46c29c5b9505d5d20ca9db` (AVR Port PR #31 merge). This
revision includes the decoupled cooperative timer poller header; its 1BITS
and 4BITS CI passed. This PR
does not add further `pw_emu` integration; it only consumes the existing
stack instrumentation for resource measurements.

The cooperative polling adaptation is
a platform adaptation of Pigweed's `TransferThread`, not a second transfer
protocol or dispatcher: the bare-metal Arduino loop cannot host Pigweed's
blocking thread loop, so the pinned upstream implementation exposes a bounded
cooperative poll operation (`_transfer_thread.Poll(2)`). The bridge owns one
upstream `Thread<1, 1>` and uses its client and server roles sequentially
across AVR Mega 2560, SAMD21 MKR WiFi 1010, and ESP32-S3 Nano ESP32.

Application-specific code remains necessary at real system boundaries:

- `EepromStream` maps a fixed-size Pigweed stream to the AVR EEPROM and protects
  the reserved boot-epoch bytes.
- The upload resource exposes an application-owned buffer with a bounded
  lifetime.
- Linux transfer handlers map Pigweed resources to bounded staging files and
  enforce path, quota, and authorization policy.
- Serial, HDLC, AEAD, and asyncio adapters connect Pigweed to the hardware and
  daemon runtime.

These are resource and security backends, not replacements for `pw_rpc` or
`pw_transfer`. Do not remove them merely to reduce line count.

## Automated build measurements

`tools/ci/compile_firmware.sh` now writes `resource_report.json` beside each
compiled firmware image. The report records the Arduino core's measured:

- Flash usage and target limit;
- static/global RAM usage, remaining RAM, and target limit.

For AVR builds it additionally records `.text`, `.data`, `.bss`, and `.noinit`
from `avr-size -A` on the linked ELF. The report is uploaded with the
`arduino-logs` CI artifact for the Mega 2560 BridgeControl firmware and the
dedicated upstream `pw_transfer` API probe.

AVR builds attempt to parse GCC `.su` files when the selected compiler emits
them from `-fstack-usage`. The AVR GCC + LTO configuration may emit no `.su`
files; in that case the JSON reports zero entries and null per-function frame
fields. When records are available, the report includes the largest individual
function frame, its function name, the record count, and non-static
(dynamic/bounded) record count. These are compiler-derived per-function data,
not a cumulative call-chain maximum and not the runtime stack peak.

The static `resource_report.json` intentionally leaves
`runtime_stack_peak_bytes` null because it is generated before execution.
Runtime stack watermarks are measured during actual emulator execution across
all three architectures:

- **AVR Mega 2560 (`simavr`):** `simavr_runner.py` writes
  `simavr-logs/arduino-avr-mega_stack_watermark.json` using the cycle-accurate
  low-water SP and peak-context records emitted by `simavr_pty_runner`.
- **SAMD21 MKR WiFi 1010 (`Renode`):** `bridge::hal::initStackCanary()` paints
  the free SRAM region between `__bss_end__` and the initial stack pointer with
  `0xA5` at startup, and `bridge::hal::getStackWatermark()` scans the untouched
  prefix against `__StackTop - __bss_end__`. `BridgeClass` emits changes over
  `HDLC_ADDRESS_LOG`, and `renode_runner.py` writes
  `renode-logs/arduino-samd-mkrwifi1010_stack_watermark.json`.
- **ESP32-S3 Nano ESP32 (`QEMU`):** `bridge::hal::getStackWatermark()` queries
  FreeRTOS `uxTaskGetStackHighWaterMark(nullptr)` on the Arduino `loopTask`
  against `getArduinoLoopTaskStackSize()`. `BridgeClass` emits changes over
  `HDLC_ADDRESS_LOG`, and `qemu_runner.py` writes
  `qemu-logs/esp32-esp32-nano_nora_stack_watermark.json`.

## Runtime stack metric semantics

The Pigweed `bridge.stack_used_bytes` metric is always present for a stable cross-board schema. When the HAL reports no stack watermark (`budget_bytes == 0`, including AVR firmware and host builds), the metric value is `UINT32_MAX` (4294967295), meaning **unavailable**, not zero bytes used. AVR's actual stack peak remains sourced from the cycle-accurate simavr SP watermark artifact; SAMD21 and ESP32-S3 publish their HAL-derived values.

## Interpreting the numbers

- The Arduino CLI summary is the cross-core build metric. It is preserved
  verbatim in `compile.log` and normalized into JSON for automation.
- AVR ELF section accounting independently checks Flash and static SRAM
  consumption after link-time optimization.
- Static SRAM is not free stack. The remaining bytes are shared by heap and
  stack; a runtime stack watermark is required to establish the actual margin.
- Measure only the canonical firmware build, with upstream `pw_transfer`
  always present. Report total Flash, static SRAM, and runtime stack watermark
  by target; do not create a disabled-transfer build or infer a removable
  feature cost from a second product configuration.
- Never extrapolate AVR resource costs to SAMD21 or ESP32-S3. Each architecture
  must be compiled and measured with its own toolchain and configuration.

No measured values are hard-coded in this document. The JSON artifacts from
the final CI head are the source of truth for the actual build.


## AVR Mega 2560 memory optimizations (Bridge PR #177)

The following changes preserve firmware services and wire behavior while reducing
state storage and transient stack pressure:

- Pin runtime modes are packed at three bits per digital pin. Six runtime states
  fit in three bits; the storage is now
  `ceil(NUM_DIGITAL_PINS * 3 / 8)` bytes. On the Mega 2560, with 70 digital pin
  indices, this changes the table from 86 bytes (70 digital + 16 analog slots)
  to 27 bytes: 59 bytes less static SRAM. All accesses still validate or iterate
  the digital-pin range.
- `PinSubscription` no longer stores an `active` boolean. The vector contains
  only active subscriptions and a disable request erases the entry. The Mega
  AVR layout is asserted at 12 bytes per entry instead of 13, saving 8 bytes at
  the configured eight-entry limit.
- Nanopb encodes `DatastorePut.value` using an upstream callback over the
  caller's bounded span. Its existing 64-byte truncation limit is preserved;
  the fixed 64-byte array is no longer embedded in the local Nanopb request.
  The callback context remains valid because `pw_rpc` encodes the unary request
  synchronously during `Put()`.
- `ProcessRunAsync.command` is assembled directly into Nanopb's final command
  field. This removes the temporary `pw::InlineString<64>` while retaining the
  original 64-byte assembled-input check and 60-byte Nanopb field truncation.

RX decoder storage and `pw_transfer` encode storage intentionally remain
separate. An inbound RPC packet is processed while its bytes still occupy the
HDLC decoder buffer; processing can synchronously trigger a transfer response
that uses the transfer encoder. Sharing those buffers would risk corrupting the
in-flight request.

These figures are compile-time storage deltas, not the final firmware's
measured SRAM total or stack peak. The exact ELF map, GCC stack-usage records,
and SimAVR runtime high-water artifact from the new PR head remain the source
of truth for final before/after numbers. No service, payload limit, test suite,
security primitive, or persistent boot-epoch behavior is removed.
