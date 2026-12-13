#include <pw_crypto/sha256.h>

#include <cstdint>
#include <limits>

#include <wolfssl/wolfcrypt/sha256.h>

namespace pw::crypto::sha256::backend {

Status DoInit(NativeSha256Context& context) {
  return wc_InitSha256(&context) == 0 ? OkStatus() : Status::Internal();
}

Status DoUpdate(NativeSha256Context& context, ConstByteSpan data) {
  if (static_cast<std::uint64_t>(data.size()) >
      static_cast<std::uint64_t>(std::numeric_limits<word32>::max())) {
    wc_Sha256Free(&context);
    return Status::InvalidArgument();
  }
  if (data.empty()) return OkStatus();

  const int status = wc_Sha256Update(
      &context, reinterpret_cast<const byte*>(data.data()),
      static_cast<word32>(data.size()));
  if (status != 0) {
    wc_Sha256Free(&context);
    return Status::Internal();
  }
  return OkStatus();
}

Status DoFinal(NativeSha256Context& context, ByteSpan out_digest) {
  if (out_digest.size() < kDigestSizeBytes) {
    wc_Sha256Free(&context);
    return Status::InvalidArgument();
  }

  const int status = wc_Sha256Final(
      &context, reinterpret_cast<byte*>(out_digest.data()));
  wc_Sha256Free(&context);
  return status == 0 ? OkStatus() : Status::Internal();
}

}  // namespace pw::crypto::sha256::backend
