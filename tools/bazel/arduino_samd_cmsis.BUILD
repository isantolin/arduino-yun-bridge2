package(default_visibility = ["//visibility:public"])

# Device and Cortex-M0+ CMSIS headers shipped with the official Arduino SAMD
# core's Atmel SAMD21 support files. Keep the external source pinned in
# MODULE.bazel; no local copies of vendor register definitions are maintained.
cc_library(
    name = "samd21g18a_cmsis",
    hdrs = glob([
        "bootloaders/mzero/Bootloader_D21/src/ASF/sam0/utils/cmsis/samd21/include/**/*.h",
        "bootloaders/mzero/Bootloader_D21/src/ASF/thirdparty/CMSIS/Include/*.h",
    ]),
    includes = [
        "bootloaders/mzero/Bootloader_D21/src/ASF/sam0/utils/cmsis/samd21/include",
        "bootloaders/mzero/Bootloader_D21/src/ASF/thirdparty/CMSIS/Include",
    ],
    defines = ["__SAMD21G18A__"],
)
