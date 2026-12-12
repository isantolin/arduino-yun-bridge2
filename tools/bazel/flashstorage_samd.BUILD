load("@rules_cc//cc:defs.bzl", "cc_library")

package(default_visibility = ["//visibility:public"])

# Pinned upstream FlashStorage 1.0.0. Each storage object reserves an
# independently aligned SAMD21 NVM row; no AVR EEPROM compatibility layer.
cc_library(
    name = "flashstorage_samd",
    srcs = ["src/FlashStorage.cpp"],
    hdrs = ["src/FlashStorage.h"],
    copts = [
        "-mcpu=cortex-m0plus",
        "-mthumb",
        "-Wno-error",
    ],
    defines = [
        "ARDUINO_ARCH_SAMD",
        "ARDUINO_SAMD_VARIANT_COMPLIANCE=10606",
        "__SAMD21G18A__",
    ],
    deps = ["@arduino_samd_cmsis//:samd21_arduino_core_compile"],
    includes = ["src"],
)
