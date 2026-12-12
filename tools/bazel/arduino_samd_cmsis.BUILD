load("@rules_cc//cc:defs.bzl", "cc_library")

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


# Compile the official Arduino SAMD core for the Arduino Zero/SAMD21G18A
# variant. The application owns main(); the core's main.cpp is intentionally
# excluded while its startup, clock, GPIO, ADC, SERCOM, and variant sources
# are compiled against the shared ArduinoCore-API dependency.
cc_library(
    name = "samd21_arduino_core_compile",
    srcs = glob(
        [
            "cores/arduino/*.c",
            "cores/arduino/*.cpp",
            "variants/arduino_zero/*.cpp",
        ],
        exclude = ["cores/arduino/main.cpp"],
    ),
    hdrs = glob([
        "cores/arduino/**/*.h",
        "variants/arduino_zero/**/*.h",
    ]),
    copts = [
        "-mcpu=cortex-m0plus",
        "-mthumb",
        "-Wno-error",
    ],
    defines = [
        "ARDUINO_ARCH_SAMD",
        "__SAMD21G18A__",
        "ARDUINO_SAMD_VARIANT_COMPLIANCE=10606",
    ],
    deps = [
        "@arduino_core_api//:arduino_core_api",
        ":samd21g18a_cmsis",
    ],
    includes = [
        "cores/arduino",
        "variants/arduino_zero",
        "bootloaders/mzero/Bootloader_D21/src/ASF/sam0/utils/cmsis/samd21/include",
        "bootloaders/mzero/Bootloader_D21/src/ASF/thirdparty/CMSIS/Include",
    ],
    visibility = ["//visibility:public"],
)


filegroup(
    name = "samd21_zero_linker_script",
    srcs = ["variants/arduino_zero/linker_scripts/gcc/flash_with_bootloader.ld"],
    visibility = ["//visibility:public"],
)
