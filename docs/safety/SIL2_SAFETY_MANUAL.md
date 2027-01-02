# Functional Safety Design Notes: Arduino MCU Bridge 2

**Standards referenced:** IEC 61508, IEC 62304, ISO 26262
**System Version:** v2.8.5+  
**Target Hardware:** Arduino Microcontroller (MCU) $\leftrightarrow$ Linux Microprocessor (MPU)

**Evidence status:** This repository documents design mechanisms and project test results; it does not contain a safety case or establish IEC 61508 SIL-2, IEC 62304, or ISO 26262 certification. Such claims require target-specific evidence and independent assessment.

---

## 1. System Safety Overview

Arduino MCU Bridge 2 implements deterministic communication mechanisms for Arduino-compatible microcontrollers and Linux-based microprocessors. The mechanisms below are design notes, not a claim of certified functional-safety compliance.

```mermaid
flowchart TD
    subgraph Power-On Phase
        A[Hardware Boot] --> B[Initialize stack sentinel and check margin]
        B --> C[POST: bounded SRAM scratch probe]
        C --> D[Cryptographic self-tests (KATs)]
        D --> E{Final stack and POST checks pass?}
        E -- No --> F[Safe State: FAULT / Pins Disabled]
        E -- Yes --> G[FSM Started / Unsynchronized]
    end

    subgraph Operational Phase (100 Hz Loop)
        G --> H[Bridge::process]
        H --> I{Stack Sentinel Check}
        I -- Overflow/Corrupt --> F
        I -- Intact --> J[Execute Tasks / Watchdog Kick]
        J --> K[Observed Process-Time Tracking]
        K --> H
    end
```

---

## 2. Core Architectural Safety Measures

### 2.1 Bounded Memory and Standard-Library Policy
* **Capacity-first firmware design**: Buffers and protocol payloads on AVR use explicit capacities and target-sized storage where required by the memory budget. Heap use must be evaluated by call path and target, not prohibited merely because an API belongs to the C++ standard library.
* **Consolidated STL**: `std::array`, `std::string_view`, standard algorithms, and other supported standard-library facilities are permitted when the selected toolchain provides them and their ABI, code size, stack use, and allocation behavior are verified. Do not replace them with parallel hand-written wrappers solely to avoid `std::`.
* **Allocation constraints**: Heap-backed containers and dynamic allocation are not permitted in safety-critical or timing-critical firmware paths unless explicitly budgeted, bounded, and verified. A whole-program link-map and allocation-symbol audit is required before making a zero-heap claim for a target.
* **Determinism**: Prefer fixed-capacity Pigweed containers or standard containers with inline/static storage for bounded firmware state. Gateway and host code may use dynamic STL facilities under their own resource policy.

### 2.2 Deterministic Finite State Machine (FSM)
* **Strongly-Typed States**: The MCU uses `bridge::fsm::BridgeFsm` with `enum class StateId : uint8_t` and typed `Event` values. `receive()` encodes the supported transitions explicitly.
* **Explicit Transitions**: Supported transitions are encoded per state. Some unhandled events remain in the current state; their safety behavior must be verified for each event/state pair.

### 2.3 Power-On Self-Test (POST)
At system startup (`Bridge.begin()`), the HAL executes `bridge::hal::run_power_on_self_tests()`:
1. **Stack sentinel and initial margin check**: Initializes the stack boundary canary (`0x55AA55AA`) and rejects startup if the sentinel or free-stack margin is already invalid.
2. **Bounded SRAM scratch probe**: Volatile, address-varying and complementary patterns are written/read from a 32-byte stack region. This is a non-destructive startup smoke test, not a full-SRAM March test; the heap and application data are not swept.
3. **Cryptographic Self-Tests**: MCU KATs cover SHA-256, HMAC-SHA256, HKDF-SHA256 session key derivation (`session-key-v2`), and single-shot + chunked ChaCha20-Poly1305 when `BRIDGE_ENABLE_POST_TESTS=1`. The daemon also checks its ChaCha20-Poly1305 library and exercises encrypted transport frames.
4. **Final stack check**: Rechecks the stack sentinel and free-stack margin after the largest diagnostic frames return.
5. **Safety Action**: If any POST or stack check fails, `enterSafeState()` is invoked immediately, disabling transmitters and driving I/O pins to a safe state.

### 2.4 Stack Integrity Monitoring (Current Coverage)
* **Boundary Sentinel**: On AVR, a 32-bit sentinel (`STACK_CANARY_VALUE = 0x55AA55AA`) is placed at the current heap/stack boundary by the AVR Port. Its four reserved bytes are included in the free-memory margin calculation.
* **POST Verification**: `run_power_on_self_tests()` checks the boundary sentinel and minimum free-memory margin before and after the bounded diagnostics. The sentinel is initialized once, immediately before these checks, after Bridge startup resources have been registered.
* **Runtime Limitation**: `BridgeClass::process()` does not currently call `checkStackOverflow()`. This release therefore does not claim continuous per-cycle stack-overflow detection or a runtime `FAULT` transition when the margin is later reduced. The watchdog is a separate mechanism and is not a substitute for stack-integrity monitoring.

### 2.5 Runtime Execution-Time Monitoring (Observed Maximum, Not WCET Proof)
* Each `BridgeClass::process()` invocation measures elapsed time with `micros()` and updates `_wcet_max_micros`, exposed through `Bridge.getWcetMaxMicros()`.
* This is the maximum observed duration of calls to `Bridge.process()` during a run. It does not measure the caller's full loop or operations outside that call, such as application sensor reads and `Bridge.sendPinEvent()`.
* An observed maximum is not a proven worst-case execution-time bound and does not guarantee that communication tasks cannot starve application work. A WCET claim requires target-specific bounds for execution paths, interrupts, and serial workloads, plus validation on the intended hardware. Host benchmarks and functional simavr runs alone do not establish that bound.

### 2.6 Hardware Watchdog Integration
* **Watchdog Supervision**: Hardware watchdog timer enabled at 4-second timeout (`wdt_enable(WDTO_4S)` on AVR, `esp_task_wdt` on ESP32, and Procd watchdog in OpenWrt).
* **Heartbeat Refreshes**: The watchdog is kicked solely if the FSM is alive and memory integrity passes.

### 2.7 Zero-Copy Static Deserialization (Nanopb 0.4.9.3)
* **`pb_decode_noinit` Semantics**: Payloads crossing the RPC boundary are decoded directly into pre-allocated static structs without memory re-zeroing (`memset`), preventing CPU cycle exhaustion and stack thrashing on resource-constrained microcontrollers.
* **Deterministic Bounds**: All variable-length fields are statically constrained via `.options` file definitions.

### 2.8 Link Authentication and Disconnect Handling
* With a configured shared secret, `LinkSync` v2 (ADR-0005) verifies host and MCU HMAC proofs over a 16-byte host nonce and a 16-byte MCU nonce (`esp_fill_random()` on ESP32; persistent dual-slot EEPROM `boot_epoch` on AVR). An empty secret explicitly disables authentication (requires `allow_insecure_link=1` on the daemon).
* With a shared secret, RPC, console, and log frames are protected by ChaCha20-Poly1305 and monotonic per-direction counters derived from `session-key-v2` over `host_nonce || mcu_nonce`. CRC-32 remains error detection, not authentication.
* Because each handshake mixes a non-repeating MCU nonce, replaying a captured `LinkSync` after `LinkReset` or MCU restart produces distinct session keys and fails authentication (unless the AVR EEPROM holding the boot epoch is erased, in which case the shared secret must be rotated).
* The explicit `LinkReset` control request is plaintext and can force a new handshake; this is not a plaintext data-frame fallback.
* Disconnects transition the link to `UNSYNCHRONIZED`, clear active AEAD session keys and pending handshake expectations, and require a new synchronization.

### 2.9 State Machines in Linux MPU (`python-statemachine`)
* **Explicit Lifecycle States**: Handshake (`HandshakeMachine`), physical link (`LinkConnectionMachine`), subprocesses (`ProcessMachine`), and cloud sessions (`GatewaySessionMachine`) use discrete state machines. Their presence alone does not establish SIL-2 determinism or certification.
* **Native Listener Hook Dispatch**: State side effects (e.g. enabling `serial_tx_allowed`, setting/clearing `link_sync_event`, escalating process termination) are executed strictly via synchronous, typed listener callbacks (`on_enter_*`, `on_exit_*`), eradicating manual glue code and race-prone polling.
* **Closed Transition Matrices & Concurrency Safety**: Illegal transitions are rejected deterministically; idempotent transitions and `allow_event_without_transition = True` prevent deadlock or unhandled exception propagation during asynchronous subprocess termination and reconnection events.

### 2.10 Google Pigweed Framing, RPC Dispatch, and Atomic Timekeeping (`pw_hdlc`, `pw_rpc`, `pw_chrono`)
* **Multi-Channel HDLC Framing (`pw_hdlc`)**: All serial frames use `pw::hdlc::DecoderBuffer` and `pw::hdlc::EncodeUIFrame` (`pw_hdlc`) with IEEE 802.3 CRC-32 FCS verification, isolating `pw_rpc` control packets (`HDLC_ADDRESS_RPC = 1`), tokenized diagnostics (`HDLC_ADDRESS_LOG = 2`), and console streams (`HDLC_ADDRESS_CONSOLE = 3`).
* **Compile-Time FNV-1a Service & Client Dispatch (`pw::rpc::Server` & `pw::rpc::Client`)**: The MCU registers 6 static Nanopb server services (`rpc::pb::pw_rpc::nanopb::<Service>::Service<Impl>`) and invokes MCU-to-MPU RPCs via generated Nanopb clients (`rpc::pb::pw_rpc::nanopb::<Service>::Client` with `pw::rpc::NanopbUnaryReceiver` and `pw::rpc::NanopbServerWriter`) over `pw::rpc::Channel` using `constexpr` `pw::tokenizer::Hash("rpc.pb.<Service>")` and `pw::tokenizer::Hash("<Method>")` identifiers without dynamic allocation; bounded STL types may be used where the selected target toolchain supports them and their memory behavior is verified.
* **Atomic Millisecond Timekeeping & Tokenized Logging (`pw::chrono::SystemClock`, `pw::log::SetLogSink`)**: `BridgeClass` uses `pw::chrono::SystemClock::now()` (backed by `pw_chrono` with 1 ms tick resolution) for atomic 32-bit millisecond timestamps across watchdog supervision, frame timeouts, handshake deadlines, and periodic pin sampling, and routes tokenized logs through `pw::log::SetLogSink`.

---

## 3. Project-Reported Safety and Test Metrics

The figures below are historical project-reported values. This manual does not identify the originating run, commit, board configuration, or calculation for every metric. They must be reproduced for the exact target and must not be treated as certification evidence.

| Metric | Reference value | Project-reported value | Evidence status |
| :--- | :--- | :--- | :--- |
| **Safe Failure Fraction (SFF)** | Requires a documented safety analysis | $> 99.2\%$ | Calculation/evidence not included here |
| **Dynamic Memory Allocation** | Target-specific property | Not established by this manual | Measure from the exact firmware ELF, link map, allocator symbols, and runtime paths before claiming zero heap |
| **Test Statement Coverage** | Test metric, not a certification threshold | **98.8%** (C++) / **98.4%** (Python) | Reproduce from the matching test run |
| **Test Branch Coverage** | Test metric, not a certification threshold | **95.7%** (C++) / **95.2%** (Python) | Reproduce from the matching test run |
| **Error Suppressions** | Audit policy | 0 suppressions | Verify with the current audit run |
