#if !defined(__ARM_ARCH_6M__) || !defined(__thumb__)
#error "SAMD21 must compile for ARMv6-M Thumb using Pigweed's Cortex-M0+ toolchain"
#endif

static_assert(sizeof(void*) == 4, "SAMD21 must use a 32-bit pointer ABI");

extern "C" int mcubridge_samd21_toolchain_probe() { return __ARM_ARCH_6M__; }
