# Cryptographic Implementation Profile (Not a FIPS 140-3 Security Policy)

**Status:** This document describes project implementation details only. It is not a CMVP-issued FIPS 140-3 Security Policy, and this repository does not claim FIPS 140-3 validation or provide a validation certificate number. KATs, library use, and standards references are not evidence of module validation.
**References:** RFC 8439, RFC 5869, NIST SP 800-56C Rev 2
**Implementation:** Arduino MCU Bridge 2 cryptographic code
---

## 1. Implementation Scope (Not a Validated Cryptographic Boundary)

When a shared secret is configured, the link authenticates `LinkSync`, derives directional session keys, and protects RPC, console, and log HDLC payloads with ChaCha20-Poly1305. This description is not an assessed or validated cryptographic-module boundary. Counter-based replay rejection applies within a session; across sessions, handshake v2 mixes an MCU-contributed nonce into the session keys so a recorded session cannot be replayed after `LinkReset` (ADR-0005).

```mermaid
graph LR
    subgraph Arduino MCU Boundary
        A[wolfCrypt 5.8.4 SHA-256 / HMAC and ForceZero zeroization]
        E[wolfCrypt HKDF / ChaCha20-Poly1305 on AVR, SAMD and ESP32]
        B[Directional session keys and counters]
    end

    subgraph Channel
        UART((pw_hdlc / pw_rpc; CRC-32 + AEAD))
    end

    subgraph Linux MPU Boundary
        D[Python cryptography HKDF / HMAC / AEAD]
    end

    A --> E
    E --> B
    B <-->|LinkSync proofs; ChaCha20-Poly1305 payloads| UART
    UART <-->|Authenticated HDLC payloads| D
```

---

## 2. Roles, Services, and Authentication

### 2.1 Supported Roles
1. **User Role**: Standard operational role capable of issuing RPC calls (I/O, Mailbox, DataStore, Console, FileSystem, SPI) over the authenticated channel.
2. **Crypto Officer Role**: Responsible for configuring pre-shared keys (`serial_shared_secret` via UCI) and triggering credential rotation (`mcubridge-rotate-credentials`).

### 2.2 Critical Security Parameters (CSPs)
* **Master Pre-Shared Key ($K_{master}$)**: 256-bit secret stored in UCI `/etc/config/mcubridge` (MPU) and compiled/provisioned in Arduino sketch (MCU).

---

## 3. Implemented Algorithms & Project Self-Tests

### 3.1 Algorithms and References

| Algorithm | Standard | Key Size | Purpose |
| :--- | :--- | :--- | :--- |
| **HKDF-SHA256** | RFC 5869; NIST SP 800-56C Rev 2 reference | 256-bit | Key Derivation Function (KDF) |
| **HMAC-SHA256** | RFC 2104 / FIPS references | 256-bit | Domain-separated `LinkSync` request and response proofs |
| **SHA-256** | FIPS 180-4 reference | 256-bit | Cryptographic Hashing |
| **ChaCha20-Poly1305** | RFC 8439 | 256-bit key, 96-bit nonce | Authenticated encryption of protected HDLC payloads |

### 3.2 Startup Known-Answer Tests (KATs)
The MCU POST runs project KATs for SHA-256, HMAC-SHA256, HKDF-SHA256 (`session-key-v2`), and single-shot + chunked ChaCha20-Poly1305. The Python daemon's integrity check tests a ChaCha20-Poly1305 vector, and transport tests exercise protected frames.

These functional regression checks are not CAVP testing or FIPS 140-3 module validation.

---

## 4. Key Management & Zeroization

### 4.1 Ephemeral Key Derivation
The host request and MCU response proofs use HKDF-SHA256 with the configured shared secret, the canonical `mcubridge-v2` salt and separate `handshake-auth` and `handshake-response-v2` info strings. The host proof is HMAC-SHA256 over the 16-byte host nonce; the MCU proof covers `host_nonce || mcu_nonce`. A separate HKDF-SHA256 derivation uses `host_nonce || mcu_nonce` as salt and `session-key-v2` as info to produce independent 256-bit keys for each direction.

### 4.2 Nonce and Replay
The daemon creates a 16-byte random nonce for each `LinkSync`; the MCU checks its exact length and answers with its own 16-byte `mcu_nonce`. The host rejects a response without a 16-byte `mcu_nonce`. Each protected frame carries an 8-byte big-endian counter used as the final eight bytes of its 96-bit nonce; the first four bytes are zero. The receiver rejects counters that are zero or not strictly greater than the last accepted counter for that direction.

The `mcu_nonce` must never repeat for the same secret; it does not need to be secret. On ESP32 it comes from the hardware RNG (`esp_fill_random()`). AVR and SAMD21 have no hardware RNG, so the MCU computes `HMAC-SHA256(HKDF(secret, info = "mcu-nonce-v2"), boot_epoch || handshake_counter)[:16]`. The 64-bit boot epoch is persisted as two copies (AVR EEPROM tail; SAMD21 NVM rows via `FlashStorage`) and advanced before the first nonce of each boot, so a torn write cannot move it backwards.

Replaying a recorded `LinkSync` after a forced `LinkReset` therefore yields fresh session keys: captured frames fail authentication and the MCU does not reuse key/nonce pairs. `LinkReset` is still accepted in plaintext, so an attacker on the transport can force resynchronisation (denial of service). `LinkReset` is not a plaintext fallback for data.

Limitation: re-flashing a SAMD21 sketch rewrites the `FlashStorage` rows, and an ISP chip erase clears the AVR EEPROM; either resets the boot epoch, after which earlier nonces can repeat. Rotate the shared secret after such operations.

### 4.3 Key Zeroization
* **C++ MCU**: wolfCrypt `ForceZero` clears derived keys, output buffers, handshake intermediates, and the stored shared secret when the bridge is reinitialized. This is not a guarantee that every library-internal copy is erased.
* **Python MPU**: `secure_zero()` overwrites the supplied mutable `bytearray` or writable `memoryview`. It cannot guarantee removal of immutable copies or every copy retained by the interpreter, allocator, or native libraries; it is not a process-wide zeroization guarantee.

### 4.4 Cloud Transport
The cloud gateway (`mcubridge-gateway-cpp`) uses Pigweed RPC over HDLC/mTLS 1.3 (wolfSSL `wolfTLSv1_3_server_method()` with `WOLFSSL_OP_NO_TICKET`), and the Linux daemon enforces `TLSVersion.TLSv1_3` minimum via Python `ssl`. This profile makes no project-specific 0-RTT or CMVP claim.
