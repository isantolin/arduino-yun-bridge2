#include <cstdint>

#include "pw_cpu_exception_cortex_m/cpu_state.h"
#include "pw_cpu_exception_cortex_m/util.h"
#include "pw_containers/vector.h"
#include "pw_function/function.h"
#include "pw_hdlc/decoder.h"
#include "pw_metric/metric.h"
#include "pw_result/result.h"
#include "pw_rpc/channel.h"
#include "pw_span/span.h"
#include "pw_status/status.h"
#include "pw_stream/stream.h"
#include "pw_tokenizer/tokenize.h"

#if !defined(__ARM_ARCH_6M__) || !defined(__thumb__)
#error "SAMD21 must compile for ARMv6-M Thumb using Pigweed's Cortex-M0+ toolchain"
#endif

static_assert(sizeof(void*) == 4, "SAMD21 must use a 32-bit pointer ABI");

// Compile-time coverage of Pigweed's portable APIs only. These aliases force
// the upstream headers and their Bazel dependency graph through the ARM
// compiler; they do not provide hardware drivers or runtime backends.
using Samd21CortexMState = pw::cpu_exception::cortex_m::pw_cpu_exception_State;
using Samd21PigweedStatus = pw::Status;
using Samd21PigweedResult = pw::Result<std::uint8_t>;
using Samd21PigweedVector = pw::Vector<std::uint8_t, 4>;
using Samd21PigweedSpan = pw::span<const std::uint8_t>;
using Samd21PigweedCallback = pw::Function<pw::Status()>;

extern "C" int mcubridge_samd21_pigweed_probe() {
  return __ARM_ARCH_6M__ + static_cast<int>(sizeof(Samd21CortexMState) > 0) +
         static_cast<int>(sizeof(Samd21PigweedVector) > 0) +
         static_cast<int>(sizeof(Samd21PigweedSpan) > 0) +
         static_cast<int>(sizeof(Samd21PigweedResult) > 0) +
         static_cast<int>(sizeof(Samd21PigweedCallback) > 0);
}
