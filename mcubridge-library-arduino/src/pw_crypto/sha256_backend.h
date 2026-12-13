#pragma once

#if defined(__xtensa__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wcpp"
#endif
#include <wolfssl/wolfcrypt/settings.h>
#include <wolfssl/wolfcrypt/sha256.h>
#if defined(__xtensa__)
#pragma GCC diagnostic pop
#endif

namespace pw::crypto::sha256::backend {

// Reuse wolfCrypt's native state; this facade must not own a second SHA-256
// context or implementation.
using NativeSha256Context = wc_Sha256;

}  // namespace pw::crypto::sha256::backend
