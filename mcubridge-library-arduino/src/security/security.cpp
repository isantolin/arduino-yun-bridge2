/*
 * This file is part of Arduino MCU Ecosystem v2.
 * Copyright (C) 2025-2026 Ignacio Santolin and contributors
 */

#include "security.h"

#include <Arduino.h>

// Arduino.h defines function-like min/max macros. Remove them before standard
// library headers are parsed; otherwise they corrupt declarations such as
// numeric_limits<T>::min()/max() and std::min/std::max.
#if defined(min)
#undef min
#endif
#if defined(max)
#undef max
#endif

#include <algorithm>
#include <array>
#include <pw_assert/assert.h>
#include <pw_bytes/endian.h>
#include <pw_bytes/span.h>
#include <pw_crypto/sha256.h>
#include <pw_span/span.h>
#if defined(__xtensa__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wcpp"
#endif
#include <wolfssl/wolfcrypt/settings.h>
#include <wolfssl/wolfcrypt/chacha20_poly1305.h>
#include <wolfssl/wolfcrypt/hmac.h>
#include <wolfssl/wolfcrypt/kdf.h>
#include <wolfssl/wolfcrypt/misc.h>
#if defined(__xtensa__)
#pragma GCC diagnostic pop
#endif

#include "config/bridge_config.h"
#include "protocol/rpc_protocol.h"

namespace rpc {
namespace security {
namespace {

static uint8_t kEmptyBuffer = 0U;

static_assert(RPC_HANDSHAKE_HKDF_OUTPUT_LENGTH == RPC_SHA256_DIGEST_SIZE,
              "Handshake HMAC scratch must hold one SHA-256 digest");
static_assert(RPC_HANDSHAKE_TAG_LENGTH <= RPC_SHA256_DIGEST_SIZE,
              "Handshake tag cannot exceed the HMAC digest");
static_assert(RPC_AEAD_KEY_SIZE * 2U <= 255U * RPC_SHA256_DIGEST_SIZE,
              "Session key output exceeds the HKDF-SHA256 limit");
#if defined(__AVR__) || defined(ARDUINO_ARCH_AVR) || \
    defined(ARDUINO_ARCH_ESP32)
static_assert(sizeof(size_t) <= sizeof(word32),
              "Embedded span sizes must fit WolfCrypt word32 lengths");
#endif

template <size_t N>
static std::array<uint8_t, N> copy_progmem(const std::array<uint8_t, N>& src) {
  std::array<uint8_t, N> dst;
#if defined(__AVR__) || defined(ARDUINO_ARCH_AVR)
  memcpy_P(dst.data(), src.data(), N);
#else
  std::copy(src.begin(), src.end(), dst.begin());
#endif
  return dst;
}

bool derive_hkdf_sha256(pw::span<const uint8_t> secret,
                        pw::span<const uint8_t> salt,
                        pw::span<const uint8_t> info,
                        pw::span<uint8_t> output) {
  // All callers provide a non-empty secret and fixed, statically bounded
  // output buffers (32-byte handshake key or 64-byte RX||TX key pair).
  // Embedded size_t is at most word32; the static assertion above enforces it.
  PW_ASSERT(!secret.empty());
  PW_ASSERT(!salt.empty());
  PW_ASSERT(!info.empty());
  PW_ASSERT(!output.empty());
  const int status =
      wc_HKDF(WC_SHA256, secret.data(), static_cast<word32>(secret.size()),
              salt.data(), static_cast<word32>(salt.size()), info.data(),
              static_cast<word32>(info.size()), output.data(),
              static_cast<word32>(output.size()));
  if (status != 0) {
    secure_zero(output);
    return false;
  }
  return true;
}

bool compute_hmac_sha256(pw::span<const uint8_t> key,
                         pw::span<const uint8_t> input,
                         pw::span<uint8_t> digest_scratch) {
  // Private call sites pass the 32-byte derived authentication key as both
  // key storage and digest scratch, and a fixed-size handshake nonce as input.
  PW_ASSERT(!key.empty());
  PW_ASSERT(!input.empty());
  PW_ASSERT(digest_scratch.size() == RPC_SHA256_DIGEST_SIZE);
  Hmac hmac{};
  if (wc_HmacInit(&hmac, nullptr, 0) != 0) {
    secure_zero(digest_scratch);
    return false;
  }

  // wc_HmacSetKey copies the key into the HMAC context's ipad/opad. The
  // caller can therefore reuse the same 32-byte buffer for the final digest.
  // This avoids a second SHA-256-sized stack buffer on AVR.
  bool ok = wc_HmacSetKey(&hmac, WC_SHA256, key.data(),
                          static_cast<word32>(key.size())) == 0;
  if (ok) {
    ok = wc_HmacUpdate(&hmac, input.data(),
                       static_cast<word32>(input.size())) == 0;
  }
#if defined(WOLF_CRYPTO_CB)
  // Crypto callbacks may retain the key pointer; keep the caller's buffer
  // unchanged until the provider has completed the final operation.
  std::array<uint8_t, RPC_SHA256_DIGEST_SIZE> full_digest = {};
  if (ok) ok = wc_HmacFinal(&hmac, full_digest.data()) == 0;
  wc_HmacFree(&hmac);
  if (ok) {
    std::copy(full_digest.begin(), full_digest.end(), digest_scratch.begin());
  } else {
    secure_zero(digest_scratch);
  }
  secure_zero(pw::span<uint8_t>(full_digest));
#else
  if (ok) ok = wc_HmacFinal(&hmac, digest_scratch.data()) == 0;
  wc_HmacFree(&hmac);
  if (!ok) secure_zero(digest_scratch);
#endif
  return ok;
}

// Combine results without short-circuiting: both cryptographic paths must
// execute regardless of the first result. Use integer operands so static
// analyzers do not mistake this constant-time intent for a boolean typo.
bool combine_ok(bool lhs, bool rhs) {
  const uint8_t lhs_value = lhs ? 1U : 0U;
  const uint8_t rhs_value = rhs ? 1U : 0U;
  return (lhs_value & rhs_value) != 0U;
}

bool verify_hmac_sha256(pw::span<uint8_t> key_and_digest,
                        pw::span<const uint8_t> input,
                        pw::span<const uint8_t> expected_mac) {
  // The public handshake verifier validates the fixed 16-byte tag length;
  // key_and_digest is always the 32-byte HKDF output buffer.
  // The HMAC provider has already copied the key into its context before it
  // overwrites this caller-owned buffer with the digest.
  const bool computed = compute_hmac_sha256(
      pw::span<const uint8_t>(key_and_digest), input, key_and_digest);
  const bool matches =
      ConstantCompare(key_and_digest.data(), expected_mac.data(),
                      static_cast<int>(expected_mac.size())) == 0;
  const bool ok = combine_ok(computed, matches);
  secure_zero(key_and_digest);
  return ok;
}

bool derive_handshake_auth_key(pw::span<const uint8_t> secret,
                               pw::span<const uint8_t> info,
                               pw::span<uint8_t> auth_key) {
  const auto salt = copy_progmem(RPC_HANDSHAKE_HKDF_SALT);
  return derive_hkdf_sha256(secret, salt, info, auth_key);
}

// Bound into the handshake: either one 16-byte value (host nonce, MCU
// counter block) or the 32-byte concatenation nonce_h || mcu_nonce.
constexpr size_t kHandshakePairLength = 2U * RPC_HANDSHAKE_NONCE_LENGTH;

bool is_handshake_message_length(size_t length) {
  return (length == RPC_HANDSHAKE_NONCE_LENGTH) ||
         (length == kHandshakePairLength);
}

// Builds nonce_h || mcu_nonce; false unless both are exactly one nonce long.
bool concat_handshake_nonces(pw::span<const uint8_t> host_nonce,
                             pw::span<const uint8_t> mcu_nonce,
                             std::array<uint8_t, kHandshakePairLength>& out) {
  const bool valid =
      (static_cast<unsigned>(host_nonce.size() == RPC_HANDSHAKE_NONCE_LENGTH) &
       static_cast<unsigned>(mcu_nonce.size() == RPC_HANDSHAKE_NONCE_LENGTH)) !=
      0U;
  if (!valid) return false;
  std::copy(host_nonce.begin(), host_nonce.end(), out.begin());
  std::copy(mcu_nonce.begin(), mcu_nonce.end(),
            out.begin() + RPC_HANDSHAKE_NONCE_LENGTH);
  return true;
}

bool derive_handshake_tag(pw::span<const uint8_t> secret,
                          pw::span<const uint8_t> nonce,
                          pw::span<const uint8_t> info,
                          pw::span<uint8_t> out_tag) {
  const bool invalid_message = !is_handshake_message_length(nonce.size());
  const bool invalid_dimensions =
      (static_cast<unsigned>(secret.empty()) |
       static_cast<unsigned>(invalid_message) |
       static_cast<unsigned>(out_tag.size() < RPC_HANDSHAKE_TAG_LENGTH)) != 0U;
  if (invalid_dimensions) {
    secure_zero(out_tag);
    return false;
  }

  secure_zero(out_tag);
  std::array<uint8_t, RPC_HANDSHAKE_HKDF_OUTPUT_LENGTH> auth_key = {};
  const bool key_ok = derive_handshake_auth_key(secret, info, auth_key);
  // Always execute the HMAC path. A failed HKDF clears auth_key, and the
  // combined result remains false; this avoids a data-dependent early exit.
  const bool hmac_ok = compute_hmac_sha256(auth_key, nonce, auth_key);
  const bool tag_ok = combine_ok(key_ok, hmac_ok);
  if (tag_ok) {
    std::copy_n(auth_key.begin(), RPC_HANDSHAKE_TAG_LENGTH, out_tag.begin());
  } else {
    secure_zero(out_tag);
  }
  secure_zero(pw::span<uint8_t>(auth_key));
  return tag_ok;
}

}  // namespace

void secure_zero(pw::span<uint8_t> buf) {
  if (!buf.empty()) {
    ForceZero(buf.data(), buf.size());
  }
}

bool derive_session_keys(pw::span<const uint8_t> secret,
                         pw::span<const uint8_t> host_nonce,
                         pw::span<const uint8_t> mcu_nonce,
                         pw::span<uint8_t> session_keys) {
  constexpr size_t kSessionKeyBytes = RPC_AEAD_KEY_SIZE * 2U;
  std::array<uint8_t, kHandshakePairLength> salt = {};
  if (secret.empty() || session_keys.size() != kSessionKeyBytes ||
      !concat_handshake_nonces(host_nonce, mcu_nonce, salt)) {
    secure_zero(session_keys);
    return false;
  }

  const auto info = copy_progmem(RPC_HANDSHAKE_HKDF_INFO_SESSION);
  // Handshake v2 (ADR-0005): the salt binds both nonces, so a replayed host
  // LinkSync derives different keys because the MCU nonce never repeats.
  // HKDF writes directly into the caller's contiguous RX||TX key storage.
  return derive_hkdf_sha256(secret, salt, info, session_keys);
}

bool derive_mcu_nonce(pw::span<const uint8_t> secret,
                      pw::span<const uint8_t> counter_block,
                      pw::span<uint8_t> out_nonce) {
  if (counter_block.size() != RPC_HANDSHAKE_NONCE_LENGTH ||
      out_nonce.size() != RPC_HANDSHAKE_NONCE_LENGTH) {
    secure_zero(out_nonce);
    return false;
  }
  const auto info = copy_progmem(RPC_HANDSHAKE_HKDF_INFO_MCU_NONCE);
  return derive_handshake_tag(secret, counter_block, info, out_nonce);
}

bool derive_mcu_nonce_from_counters(pw::span<const uint8_t> secret,
                                    uint64_t boot_epoch,
                                    uint64_t handshake_counter,
                                    pw::span<uint8_t> out_nonce) {
  if (secret.empty() || out_nonce.size() != RPC_HANDSHAKE_NONCE_LENGTH ||
      handshake_counter == UINT64_MAX) {
    secure_zero(out_nonce);
    return false;
  }

  std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH> counter_block{};
  pw::bytes::CopyInOrder(pw::endian::big, boot_epoch, counter_block.data());
  pw::bytes::CopyInOrder(pw::endian::big, handshake_counter,
                         counter_block.data() + sizeof(uint64_t));
  const bool ok = derive_mcu_nonce(secret, counter_block, out_nonce);
  if (!ok) secure_zero(out_nonce);
  return ok;
}

bool aead_encrypt(pw::span<const uint8_t> key, pw::span<const uint8_t> nonce,
                  pw::span<const uint8_t> aad,
                  pw::span<const uint8_t> plaintext,
                  pw::span<uint8_t> ciphertext, pw::span<uint8_t> tag) {
  const bool invalid_dimensions =
      (static_cast<unsigned>(key.size() != RPC_AEAD_KEY_SIZE) |
       static_cast<unsigned>(nonce.size() != RPC_AEAD_NONCE_SIZE) |
       static_cast<unsigned>(ciphertext.size() < plaintext.size()) |
       static_cast<unsigned>(tag.size() != RPC_AEAD_TAG_SIZE)) != 0U;
  if (invalid_dimensions) {
    secure_zero(ciphertext);
    secure_zero(tag);
    return false;
  }

  const uint8_t* aad_data = aad.empty() ? &kEmptyBuffer : aad.data();
  const uint8_t* plaintext_data =
      plaintext.empty() ? &kEmptyBuffer : plaintext.data();
  uint8_t* ciphertext_data =
      ciphertext.empty() ? &kEmptyBuffer : ciphertext.data();
  const int status = wc_ChaCha20Poly1305_Encrypt(
      key.data(), nonce.data(), aad_data, static_cast<word32>(aad.size()),
      plaintext_data, static_cast<word32>(plaintext.size()), ciphertext_data,
      tag.data());
  if (status != 0) {
    secure_zero(ciphertext);
    secure_zero(tag);
    return false;
  }
  return true;
}

bool aead_encrypt_chunked(pw::span<const uint8_t> key,
                          pw::span<const uint8_t> nonce,
                          pw::span<const uint8_t> aad,
                          pw::span<const uint8_t> plaintext,
                          const AeadOutputSink& sink) {
  // A 32-byte chunk keeps the stack cost constant regardless of frame size;
  // the previous one-shot path needed a frame-sized (256 B on AVR) envelope.
  constexpr size_t kChunkSize = 32U;
  constexpr size_t kMaxChunks =
      (kAeadChunkedMaxPlaintext + kChunkSize - 1U) / kChunkSize;
  const bool invalid_dimensions =
      (key.size() != RPC_AEAD_KEY_SIZE) ||
      (nonce.size() != RPC_AEAD_NONCE_SIZE) ||
      (plaintext.size() > kAeadChunkedMaxPlaintext) || (sink == nullptr);
  if (invalid_dimensions) return false;

  ChaChaPoly_Aead aead{};
  bool ok = wc_ChaCha20Poly1305_Init(&aead, key.data(), nonce.data(),
                                     CHACHA20_POLY1305_AEAD_ENCRYPT) == 0;
  if (ok && !aad.empty()) {
    ok = wc_ChaCha20Poly1305_UpdateAad(&aead, aad.data(),
                                       static_cast<word32>(aad.size())) == 0;
  }

  std::array<uint8_t, kChunkSize> chunk = {};
  size_t offset = 0U;
  // Bounded pass count (SIL-2: no unbounded loops). A counted loop avoids
  // keeping a pass-count array alive on the already constrained AVR stack.
  for (size_t pass = 0U; ok && pass < kMaxChunks; ++pass) {
    if (offset >= plaintext.size()) break;
    const size_t count = std::min(chunk.size(), plaintext.size() - offset);
    const bool encrypted =
        wc_ChaCha20Poly1305_UpdateData(&aead, plaintext.data() + offset,
                                       chunk.data(),
                                       static_cast<word32>(count)) == 0;
    offset += count;
    ok = encrypted && sink(pw::span<const uint8_t>(chunk.data(), count));
  }

  std::array<uint8_t, RPC_AEAD_TAG_SIZE> tag = {};
  if (ok) {
    ok = wc_ChaCha20Poly1305_Final(&aead, tag.data()) == 0 &&
         sink(pw::span<const uint8_t>(tag));
  }
  secure_zero(pw::span<uint8_t>(chunk));
  secure_zero(pw::span<uint8_t>(tag));
  ForceZero(&aead, sizeof(aead));
  return ok;
}

bool aead_decrypt(pw::span<const uint8_t> key, pw::span<const uint8_t> nonce,
                  pw::span<const uint8_t> aad,
                  pw::span<const uint8_t> ciphertext,
                  pw::span<const uint8_t> tag, pw::span<uint8_t> plaintext) {
  const bool invalid_dimensions =
      (static_cast<unsigned>(key.size() != RPC_AEAD_KEY_SIZE) |
       static_cast<unsigned>(nonce.size() != RPC_AEAD_NONCE_SIZE) |
       static_cast<unsigned>(ciphertext.size() > plaintext.size()) |
       static_cast<unsigned>(tag.size() != RPC_AEAD_TAG_SIZE)) != 0U;
  if (invalid_dimensions) {
    secure_zero(plaintext);
    return false;
  }

  const uint8_t* aad_data = aad.empty() ? &kEmptyBuffer : aad.data();
  const uint8_t* ciphertext_data =
      ciphertext.empty() ? &kEmptyBuffer : ciphertext.data();
  uint8_t* plaintext_data =
      plaintext.empty() ? &kEmptyBuffer : plaintext.data();
  const bool ok =
      (wc_ChaCha20Poly1305_Decrypt(
           key.data(), nonce.data(), aad_data, static_cast<word32>(aad.size()),
           ciphertext_data, static_cast<word32>(ciphertext.size()), tag.data(),
           plaintext_data) == 0);
  if (!ok) {
    secure_zero(plaintext);
  }
  return ok;
}

bool handshake_generate_tag(pw::span<const uint8_t> secret,
                            pw::span<const uint8_t> nonce,
                            pw::span<uint8_t> out_tag) {
  const auto info = copy_progmem(RPC_HANDSHAKE_HKDF_INFO_AUTH);
  return derive_handshake_tag(secret, nonce, info, out_tag);
}

bool handshake_generate_response_tag(pw::span<const uint8_t> secret,
                                     pw::span<const uint8_t> host_nonce,
                                     pw::span<const uint8_t> mcu_nonce,
                                     pw::span<uint8_t> out_tag) {
  std::array<uint8_t, kHandshakePairLength> message = {};
  if (!concat_handshake_nonces(host_nonce, mcu_nonce, message)) {
    secure_zero(out_tag);
    return false;
  }
  const auto info = copy_progmem(RPC_HANDSHAKE_HKDF_INFO_RESPONSE);
  return derive_handshake_tag(secret, message, info, out_tag);
}

bool handshake_verify_tag(pw::span<const uint8_t> secret,
                          pw::span<const uint8_t> nonce,
                          pw::span<const uint8_t> received_tag) {
  const bool invalid_dimensions =
      (static_cast<unsigned>(secret.empty()) |
       static_cast<unsigned>(nonce.size() != RPC_HANDSHAKE_NONCE_LENGTH) |
       static_cast<unsigned>(received_tag.size() !=
                             RPC_HANDSHAKE_TAG_LENGTH)) != 0U;
  if (invalid_dimensions) return false;

  const auto info = copy_progmem(RPC_HANDSHAKE_HKDF_INFO_AUTH);
  std::array<uint8_t, RPC_HANDSHAKE_HKDF_OUTPUT_LENGTH> auth_key = {};
  const bool key_ok = derive_handshake_auth_key(secret, info, auth_key);
  const bool hmac_ok =
      verify_hmac_sha256(pw::span<uint8_t>(auth_key), nonce, received_tag);
  const bool ok = combine_ok(key_ok, hmac_ok);
  secure_zero(pw::span<uint8_t>(auth_key));
  return ok;
}

#if BRIDGE_ENABLE_POST_TESTS

static constexpr std::array<uint8_t, 3> kat_sha256_msg PROGMEM = {
    {'a', 'b', 'c'}};
static constexpr std::array<uint8_t, 32> kat_sha256_expected PROGMEM = {
    {0xBA, 0x78, 0x16, 0xBF, 0x8F, 0x01, 0xCF, 0xEA, 0x41, 0x41, 0x40,
     0xDE, 0x5D, 0xAE, 0x22, 0x23, 0xB0, 0x03, 0x61, 0xA3, 0x96, 0x17,
     0x7A, 0x9C, 0xB4, 0x10, 0xFF, 0x61, 0xF2, 0x00, 0x15, 0xAD}};
static constexpr std::array<uint8_t, 3> kat_hmac_key PROGMEM = {
    {'k', 'e', 'y'}};
static constexpr std::array<uint8_t, 56> kat_hmac_data PROGMEM = {
    {'J', 'o', 'v', 'e', 'n',  'c',  'i', 'l', 'l', 'o',  ' ',  'e', 'm', 'p',
     'o', 'n', 'z', 'o', 0xC3, 0xB1, 'a', 'd', 'o', ' ',  'd',  'e', ' ', 'w',
     'h', 'i', 's', 'k', 'y',  ',',  ' ', 'q', 'u', 0xC3, 0xA9, ' ', 'f', 'i',
     'g', 'u', 'r', 'i', 't',  'a',  's', ' ', 'e', 'x',  'h',  'i', 'b', 'e'}};
static constexpr std::array<uint8_t, 32> kat_hmac_expected PROGMEM = {
    {0x53, 0x75, 0x96, 0x3F, 0x9E, 0x70, 0x9B, 0x58, 0x41, 0x50, 0x41,
     0xBA, 0xD2, 0xD4, 0x4D, 0xE2, 0x1F, 0x50, 0x80, 0x0E, 0x08, 0x41,
     0xB8, 0x7E, 0x0D, 0xAD, 0xFC, 0xDF, 0xE3, 0x62, 0xB2, 0x6C}};
static constexpr std::array<uint8_t, 10> kat_handshake_secret PROGMEM = {
    {'s', 'h', 'a', 'r', 'e', 'd', '-', 'k', 'e', 'y'}};
static constexpr std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH>
    kat_handshake_nonce PROGMEM = {{0xAB, 0xAB, 0xAB, 0xAB, 0xAB, 0xAB, 0xAB,
                                    0xAB, 0xAB, 0xAB, 0xAB, 0xAB, 0xAB, 0xAB,
                                    0xAB, 0xAB}};
static constexpr std::array<uint8_t, RPC_HANDSHAKE_TAG_LENGTH>
    kat_handshake_request_tag PROGMEM = {{0xF0, 0x7A, 0x5A, 0xA1, 0x34, 0x05,
                                          0x71, 0x5B, 0x8B, 0x54, 0xEF, 0xDE,
                                          0x57, 0xAC, 0x81, 0x30}};
static constexpr std::array<uint8_t, RPC_HANDSHAKE_TAG_LENGTH>
    kat_handshake_response_tag PROGMEM = {{0x31, 0x51, 0xD9, 0xCE, 0x73, 0x2D,
                                           0xEA, 0x90, 0x56, 0x03, 0x1A, 0x4C,
                                           0x4A, 0x33, 0xBE, 0x70}};
// Handshake v2 (ADR-0005): MCU nonce used by the response-tag KAT, and the
// expected MCU nonce derived from an all-zero counter block.
static constexpr std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH>
    kat_handshake_mcu_nonce PROGMEM = {{0xCD, 0xCD, 0xCD, 0xCD, 0xCD, 0xCD,
                                        0xCD, 0xCD, 0xCD, 0xCD, 0xCD, 0xCD,
                                        0xCD, 0xCD, 0xCD, 0xCD}};
static constexpr std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH>
    kat_mcu_nonce_from_zero_counter PROGMEM = {
        {0x3A, 0xBC, 0xD1, 0x2C, 0x55, 0xA6, 0x7D, 0x46, 0x85, 0x94, 0xB1, 0xAE,
         0x91, 0xCC, 0x5D, 0x44}};
static constexpr std::array<uint8_t, RPC_AEAD_KEY_SIZE> kat_aead_key PROGMEM = {
    {0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89, 0x8A,
     0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90, 0x91, 0x92, 0x93, 0x94, 0x95,
     0x96, 0x97, 0x98, 0x99, 0x9A, 0x9B, 0x9C, 0x9D, 0x9E, 0x9F}};
static constexpr std::array<uint8_t, RPC_AEAD_NONCE_SIZE> kat_aead_nonce
    PROGMEM = {{0x07, 0x00, 0x00, 0x00, 0x40, 0x41, 0x42, 0x43, 0x44, 0x45,
                0x46, 0x47}};
static constexpr std::array<uint8_t, 12> kat_aead_aad PROGMEM = {
    {0x50, 0x51, 0x52, 0x53, 0xC0, 0xC1, 0xC2, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7}};
static constexpr std::array<uint8_t, 4> kat_aead_plaintext PROGMEM = {
    {'t', 'e', 's', 't'}};
static constexpr std::array<uint8_t, 4> kat_aead_ciphertext PROGMEM = {
    {0xEB, 0x1E, 0x9A, 0x29}};
static constexpr std::array<uint8_t, RPC_AEAD_TAG_SIZE> kat_aead_tag PROGMEM = {
    {0x7D, 0xCA, 0x84, 0x79, 0x78, 0x7A, 0x5C, 0x19, 0x0F, 0x58, 0xEE, 0xDA,
     0xE6, 0xA0, 0x6B, 0xCF}};
static constexpr std::array<uint8_t, RPC_AEAD_KEY_SIZE * 2U>
    kat_session_keys_expected PROGMEM = {{
        0xD3, 0xE9, 0x1D, 0x2A, 0x82, 0xDA, 0x25, 0x7E, 0x8A, 0x6A, 0xAB,
        0x60, 0xB5, 0x81, 0xCB, 0x33, 0xCC, 0x95, 0x3C, 0x4A, 0x3B, 0xDE,
        0x54, 0x8F, 0x7A, 0x07, 0xA8, 0xE8, 0xDB, 0xC2, 0x11, 0x6B, 0x04,
        0x22, 0x5C, 0x74, 0xDC, 0xB3, 0xF1, 0xDE, 0x5D, 0x00, 0x0D, 0xFA,
        0xEC, 0xA1, 0xD8, 0xBB, 0x6A, 0x08, 0x4E, 0xB1, 0x37, 0x9D, 0x63,
        0x55, 0x1C, 0xC0, 0x76, 0x56, 0x3A, 0xE5, 0x33, 0xE8,
    }};

// Each known-answer test runs in its own non-inlined frame and copies only its
// own vectors out of PROGMEM. Inlined into one function, the copies of every
// vector, the SHA-256 context and the nested HMAC/HKDF frames were all live at
// once (~550 B frame), overflowing the ATmega2560 stack into .bss during POST.
[[gnu::noinline]] static bool run_sha256_kat() {
  const auto sha_msg = copy_progmem(kat_sha256_msg);
  const auto sha_expected = copy_progmem(kat_sha256_expected);
  std::array<uint8_t, RPC_SHA256_DIGEST_SIZE> digest = {};
  const auto hash_status = pw::crypto::sha256::Hash(
      pw::as_bytes(pw::span<const uint8_t>(sha_msg.data(), sha_msg.size())),
      pw::as_writable_bytes(pw::span<uint8_t>(digest)));
  const bool digest_matches =
      std::equal(digest.begin(), digest.end(), sha_expected.begin());
  const bool ok = combine_ok(hash_status.ok(), digest_matches);
  secure_zero(pw::span<uint8_t>(digest));
  return ok;
}

[[gnu::noinline]] static bool run_hmac_kat() {
  const auto hmac_key = copy_progmem(kat_hmac_key);
  const auto hmac_data = copy_progmem(kat_hmac_data);
  const auto hmac_expected = copy_progmem(kat_hmac_expected);
  std::array<uint8_t, RPC_SHA256_DIGEST_SIZE> hmac_result = {};
  bool ok = compute_hmac_sha256(hmac_key, hmac_data, hmac_result);
  ok = combine_ok(ok, std::equal(hmac_result.begin(), hmac_result.end(),
                                 hmac_expected.begin()));
  secure_zero(pw::span<uint8_t>(hmac_result));
  return ok;
}

[[gnu::noinline]] static bool run_handshake_kat() {
  const auto handshake_secret = copy_progmem(kat_handshake_secret);
  const auto handshake_nonce = copy_progmem(kat_handshake_nonce);
  const auto handshake_request_expected =
      copy_progmem(kat_handshake_request_tag);
  const auto handshake_response_expected =
      copy_progmem(kat_handshake_response_tag);
  std::array<uint8_t, RPC_HANDSHAKE_TAG_LENGTH> handshake_request = {};
  std::array<uint8_t, RPC_HANDSHAKE_TAG_LENGTH> handshake_response = {};
  bool ok = handshake_generate_tag(handshake_secret, handshake_nonce,
                                   handshake_request);
  ok = combine_ok(ok,
                  std::equal(handshake_request.begin(), handshake_request.end(),
                             handshake_request_expected.begin()));
  ok = combine_ok(ok, handshake_verify_tag(handshake_secret, handshake_nonce,
                                           handshake_request_expected));
  const auto handshake_mcu_nonce = copy_progmem(kat_handshake_mcu_nonce);
  ok = combine_ok(ok, handshake_generate_response_tag(
                          handshake_secret, handshake_nonce,
                          handshake_mcu_nonce, handshake_response));
  ok = combine_ok(
      ok, std::equal(handshake_response.begin(), handshake_response.end(),
                     handshake_response_expected.begin()));
  secure_zero(pw::span<uint8_t>(handshake_request));
  secure_zero(pw::span<uint8_t>(handshake_response));
  return ok;
}

[[gnu::noinline]] static bool run_mcu_nonce_kat() {
  const auto secret = copy_progmem(kat_handshake_secret);
  const auto expected = copy_progmem(kat_mcu_nonce_from_zero_counter);
  const std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH> zero_counter = {};
  std::array<uint8_t, RPC_HANDSHAKE_NONCE_LENGTH> derived = {};
  bool ok = derive_mcu_nonce(secret, zero_counter, derived);
  ok = combine_ok(ok,
                  std::equal(derived.begin(), derived.end(), expected.begin()));
  secure_zero(pw::span<uint8_t>(derived));
  return ok;
}

[[gnu::noinline]] static bool run_aead_kat() {
  const auto aead_key = copy_progmem(kat_aead_key);
  const auto aead_nonce = copy_progmem(kat_aead_nonce);
  const auto aead_aad = copy_progmem(kat_aead_aad);
  const auto aead_plaintext = copy_progmem(kat_aead_plaintext);
  const auto aead_expected = copy_progmem(kat_aead_ciphertext);
  const auto aead_expected_tag = copy_progmem(kat_aead_tag);
  std::array<uint8_t, 4> ciphertext = {};
  std::array<uint8_t, RPC_AEAD_TAG_SIZE> tag = {};
  std::array<uint8_t, 4> decrypted = {};
  bool ok = aead_encrypt(aead_key, aead_nonce, aead_aad, aead_plaintext,
                         ciphertext, tag);
  ok = combine_ok(ok, std::equal(ciphertext.begin(), ciphertext.end(),
                                 aead_expected.begin()));
  ok = combine_ok(
      ok, std::equal(tag.begin(), tag.end(), aead_expected_tag.begin()));
  ok =
      combine_ok(ok, aead_decrypt(aead_key, aead_nonce, aead_aad, aead_expected,
                                  aead_expected_tag, decrypted));
  ok = combine_ok(ok, std::equal(decrypted.begin(), decrypted.end(),
                                 aead_plaintext.begin()));

  auto invalid_tag = aead_expected_tag;
  invalid_tag[0] ^= 0x01U;
  std::array<uint8_t, 4> rejected_plaintext = {0xAAU, 0xAAU, 0xAAU, 0xAAU};
  ok = combine_ok(ok,
                  !aead_decrypt(aead_key, aead_nonce, aead_aad, aead_expected,
                                invalid_tag, rejected_plaintext));
  const std::array<uint8_t, 4> zero_plaintext = {};
  ok = combine_ok(
      ok, std::equal(rejected_plaintext.begin(), rejected_plaintext.end(),
                     zero_plaintext.begin()));

  secure_zero(pw::span<uint8_t>(ciphertext));
  secure_zero(pw::span<uint8_t>(tag));
  secure_zero(pw::span<uint8_t>(decrypted));
  secure_zero(pw::span<uint8_t>(rejected_plaintext));
  return ok;
}

[[gnu::noinline]] static bool run_session_kdf_kat() {
  const auto secret = copy_progmem(kat_handshake_secret);
  const auto host_nonce = copy_progmem(kat_handshake_nonce);
  const auto mcu_nonce = copy_progmem(kat_handshake_mcu_nonce);
  const auto expected = copy_progmem(kat_session_keys_expected);
  std::array<uint8_t, RPC_AEAD_KEY_SIZE * 2U> derived = {};
  bool ok = derive_session_keys(secret, host_nonce, mcu_nonce, derived);
  ok = combine_ok(ok,
                  std::equal(derived.begin(), derived.end(), expected.begin()));
  secure_zero(pw::span<uint8_t>(derived));
  return ok;
}

[[gnu::noinline]] static bool run_aead_chunked_kat() {
  const auto aead_key = copy_progmem(kat_aead_key);
  const auto aead_nonce = copy_progmem(kat_aead_nonce);
  const auto aead_aad = copy_progmem(kat_aead_aad);
  const auto aead_plaintext = copy_progmem(kat_aead_plaintext);
  const auto aead_expected = copy_progmem(kat_aead_ciphertext);
  const auto aead_expected_tag = copy_progmem(kat_aead_tag);
  std::array<uint8_t, 4U + RPC_AEAD_TAG_SIZE> streamed = {};
  size_t written = 0U;
  const auto sink_fn = [&streamed, &written](pw::span<const uint8_t> chunk) {
    if (written + chunk.size() > streamed.size()) return false;
    std::copy(chunk.begin(), chunk.end(), streamed.begin() + written);
    written += chunk.size();
    return true;
  };
  bool ok = aead_encrypt_chunked(aead_key, aead_nonce, aead_aad, aead_plaintext,
                                 AeadOutputSink(sink_fn));
  ok = combine_ok(ok, written == streamed.size());
  ok = combine_ok(ok, std::equal(aead_expected.begin(), aead_expected.end(),
                                 streamed.begin()));
  ok = combine_ok(ok,
                  std::equal(aead_expected_tag.begin(), aead_expected_tag.end(),
                             streamed.begin() + 4U));
  secure_zero(pw::span<uint8_t>(streamed));
  return ok;
}

bool run_cryptographic_self_tests() {
  // Run every KAT regardless of earlier results (no short-circuit).
  bool ok = run_sha256_kat();
  ok = combine_ok(ok, run_hmac_kat());
  ok = combine_ok(ok, run_handshake_kat());
  ok = combine_ok(ok, run_mcu_nonce_kat());
  ok = combine_ok(ok, run_session_kdf_kat());
  ok = combine_ok(ok, run_aead_kat());
  ok = combine_ok(ok, run_aead_chunked_kat());
  return ok;
}

#else
bool run_cryptographic_self_tests() { return true; }
#endif  // BRIDGE_ENABLE_POST_TESTS

}  // namespace security
}  // namespace rpc
