#pragma once

#include <wolfssl/wolfcrypt/sha256.h>

namespace pw::crypto::sha256::backend {

// Reuse wolfCrypt's native state; this facade must not own a second SHA-256
// context or implementation.
using NativeSha256Context = wc_Sha256;

}  // namespace pw::crypto::sha256::backend
