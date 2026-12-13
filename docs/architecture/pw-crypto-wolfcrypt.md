# Pigweed SHA-256 facade backed by wolfCrypt

Bridge routes Pigweed's `pw_crypto::sha256` facade through the same wolfCrypt build already used by `rpc::security`.

## Ownership

- `.bazelrc` selects `//mcubridge-library-arduino:pw_crypto_wolfcrypt_backend` through Pigweed's `@pigweed//pw_crypto:sha256_backend` label flag for Bridge builds.
- The backend exposes wolfCrypt's `wc_Sha256` as Pigweed's `NativeSha256Context` and maps the facade's `DoInit`, `DoUpdate`, and `DoFinal` calls to `wc_InitSha256`, `wc_Sha256Update`, and `wc_Sha256Final`.
- It compiles against the existing `@wolfssl//:wolfssl` target and the repository's `WOLFSSL_USER_SETTINGS`; it does not vendor another hash implementation, add a second crypto library, or allocate dynamically.
- The Bridge SHA-256 POST known-answer test uses `pw::crypto::sha256::Hash`, so it validates the selected facade/backend instead of calling wolfCrypt's SHA-256 API directly.

## Primitive boundaries

The pinned Pigweed revision provides a SHA-256 facade, but not equivalent public facades for the HMAC, HKDF, and ChaCha20-Poly1305 operations used by the current Bridge protocol. Those operations continue to use wolfCrypt directly. They must not be recreated from hand-written composition of SHA-256 or replaced with a second implementation.

The Linux Gateway continues to use its separate `wolfssl_tls` target for TLS 1.3. The MCU's existing wolfCrypt-only target and its no-malloc/AVR SRAM settings remain the cryptographic implementation used by Bridge firmware.

## AVR Port separation

The standalone AVR Port keeps `pw_crypto_avr` selected by its own `build:avr_target` configuration for its independent test runner. That test-only provider is not linked into Bridge firmware. Bridge selects wolfCrypt, and the two SHA-256 backends are never linked into the same Bridge firmware image.

## Validation

The Bridge POST known-answer test checks the facade output against the SHA-256 expected vector. CI must additionally build host tests, ATmega2560 firmware, and Nano ESP32 firmware with the selected backend. Flash, static SRAM, and stack measurements remain release gates for the ATmega2560.
