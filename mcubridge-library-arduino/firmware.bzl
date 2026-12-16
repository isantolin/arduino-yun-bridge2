"""Reusable Bazel firmware and example builders for Arduino MCU Bridge 2."""

load("@avr//cc:defs.bzl", "avr_cc_binary")
load("@rules_cc//cc:defs.bzl", "cc_binary", "cc_library")

AVR_FIRMWARE_COPTS = [
    "-flto",
    "-fstack-usage",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-Wno-unused-parameter",
    "-Wno-pedantic",
    "-DPW_CHECKSUM_CRC32_DEFAULT_IMPL=PW_CHECKSUM_CRC32_4BITS",
]

AVR_FIRMWARE_BASE_LINKOPTS = [
    "-Wl,--gc-sections",
    "-Wl,--print-memory-usage",
    "-flto",
]

AVR_FIRMWARE_INCLUDES = [
    "src",
    "src/config",
    "src/protocol",
]

AVR_FIRMWARE_DEPS = [
    "//mcubridge-library-arduino:bridge_lib",
    "@arduino_avr_core//:core",
    "@arduino_avr_core//:spi",
    "@arduino_avr_core//:eeprom",
    "@avr_pigweed_port//:avr_tokenizer_linker_script",
    "@avr_pigweed_port//pw_chrono_mcu:pw_chrono_mcu_system_clock_arduino",
    "@avr_pigweed_port//pw_metric_avr:pw_metric_avr",
    "@pigweed//pw_assert:backend_impl",
    "@pigweed//pw_assert:assert_backend_impl",
    "@pigweed//pw_assert:check_backend_impl",
    "@pigweed//pw_build:default_link_extra_lib",
    "@pigweed//pw_bytes",
    "@pigweed//pw_chrono:system_clock",
    "@pigweed//pw_checksum",
    "@pigweed//pw_containers:vector",
    "@pigweed//pw_hdlc:pw_hdlc",
    "@pigweed//pw_log:backend_impl",
    "@pigweed//pw_result",
    "@pigweed//pw_span",
    "@pigweed//pw_status",
    "@pigweed//pw_stream",
    "@pigweed//pw_sync:no_lock",
    "@pigweed//pw_varint",
]

ESP32_FIRMWARE_COPTS = [
    # The SDK response files can overwrite board identity macros. Force-include
    # the canonical Nano ESP32 definitions from the Port's exported tools path.
    "-include",
    "nano_esp32_build_config.h",
    "-Wall",
    "-Wextra",
    "-Werror",
    "-Wno-unused-parameter",
    "-ffunction-sections",
    "-fdata-sections",
    "-fno-exceptions",
    "-fno-rtti",
]

def bridge_avr_firmware(
        name,
        srcs,
        deps = [],
        local_defines = [],
        map_name = None):
    """Build and link an ATmega2560 Bridge firmware or example binary."""
    resolved_map = map_name if map_name != None else "{}.map".format(name)
    avr_cc_binary(
        name = name,
        srcs = [
            "//mcubridge-library-arduino:src/BridgeInstance.cpp",
            "@arduino_avr_core//:arduino_main",
            "@avr_pigweed_port//:src/cxx_abi_stubs.cpp",
        ] + srcs,
        compatible_mcus = ["atmega2560"],
        copts = AVR_FIRMWARE_COPTS,
        local_defines = local_defines,
        includes = AVR_FIRMWARE_INCLUDES,
        linkopts = AVR_FIRMWARE_BASE_LINKOPTS + [
            "-Wl,-Map=$(BINDIR)/mcubridge-library-arduino/{},--cref".format(resolved_map),
        ],
        deps = AVR_FIRMWARE_DEPS + deps,
    )

def bridge_samd21_firmware(
        name,
        srcs,
        deps = [],
        defines = [],
        local_defines = []):
    """Build and link a SAMD21G18A Bridge firmware binary once HAL backends exist."""
    cc_binary(
        name = name,
        srcs = [
            "//mcubridge-library-arduino:src/BridgeInstance.cpp",
        ] + srcs,
        additional_linker_inputs = [
            "@arduino_samd_cmsis//:samd21_zero_linker_script",
        ],
        copts = [
            "-mcpu=cortex-m0plus",
            "-mthumb",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-Wno-unused-parameter",
            "-ffunction-sections",
            "-fdata-sections",
            "-fno-exceptions",
            "-fno-rtti",
        ],
        defines = [
            "BRIDGE_PLATFORM_SAMD=1",
            "ARDUINO_ARCH_SAMD",
            "__SAMD21G18A__",
        ] + defines,
        includes = AVR_FIRMWARE_INCLUDES,
        linkopts = [
            "-mcpu=cortex-m0plus",
            "-mthumb",
            "-Wl,-T,$(location @arduino_samd_cmsis//:samd21_zero_linker_script)",
            "-Wl,--gc-sections",
        ],
        local_defines = local_defines,
        target_compatible_with = ["//platforms:samd21_mcu"],
        deps = [
            "//mcubridge-library-arduino:bridge_lib",
            "@arduino_samd_cmsis//:samd21_arduino_core_compile",
            "@arduino_samd_cmsis//:samd21_arduino_spi",
            "@flashstorage_samd//:flashstorage_samd",
            "@pigweed//pw_assert:backend_impl",
            "@pigweed//pw_log:backend_impl",
        ] + deps,
    )

def bridge_esp32_firmware(
        name,
        srcs,
        deps = [],
        defines = [],
        local_defines = [],
        qemu = False):
    """Build and link an Arduino Nano ESP32 Bridge firmware or example binary."""
    entrypoint_src = [] if qemu else ["@avr_pigweed_port//:esp32s3_arduino_main"]
    qemu_deps = [
        "//tools/emulation/qemu:esp32_qemu_stubs",
        "@avr_pigweed_port//:esp32s3_arduino_main_qemu",
    ] if qemu else []
    qemu_defines = ["BRIDGE_QEMU_UART0=1"] if qemu else []
    cc_binary(
        name = name,
        srcs = [
            "//mcubridge-library-arduino:src/BridgeInstance.cpp",
        ] + entrypoint_src + srcs,
        copts = ESP32_FIRMWARE_COPTS,
        defines = qemu_defines + defines,
        local_defines = local_defines,
        deps = [
            "//mcubridge-library-arduino:bridge_lib",
            "@avr_pigweed_port//:esp32s3_arduino_core",
        ] + qemu_deps + deps,
        additional_linker_inputs = [
            "@avr_pigweed_port//:esp32s3_sdk_static_libraries",
            "@avr_pigweed_port//:esp32s3_sdk_linker_inputs",
        ],
        target_compatible_with = ["@avr_pigweed_port//platforms:esp32s3"],
    )

def bridge_example_firmware(name, sketch, include_qemu = False):
    """Generate a C++ translation unit for an Arduino .ino example and build AVR/ESP32 binaries."""
    wrapper_name = "{}_sketch_tu".format(name)
    wrapper_file = "{}_sketch.cpp".format(name)
    sketch_hdr_name = "{}_sketch".format(name)
    include_path = "mcubridge-library-arduino/{}".format(sketch)

    native.genrule(
        name = wrapper_name,
        outs = [wrapper_file],
        cmd = "echo '#include \"{}\"' > $@".format(include_path),
    )

    cc_library(
        name = sketch_hdr_name,
        textual_hdrs = [sketch],
    )

    bridge_avr_firmware(
        name = "{}_mega2560".format(name),
        srcs = [":{}".format(wrapper_name)],
        deps = [":{}".format(sketch_hdr_name)],
    )

    bridge_esp32_firmware(
        name = "{}_nano_esp32".format(name),
        srcs = [":{}".format(wrapper_name)],
        deps = [":{}".format(sketch_hdr_name)],
    )

    if include_qemu:
        bridge_esp32_firmware(
            name = "{}_nano_esp32_qemu".format(name),
            srcs = [":{}".format(wrapper_name)],
            deps = [":{}".format(sketch_hdr_name)],
            qemu = True,
        )

def bridge_esp32_flash_images(
        elf_target,
        image_name,
        flash_name,
        info_name = None):
    """Package a Nano ESP32 ELF into an esptool ROM image and merged 16 MiB flash image."""
    image_stem = image_name[:-6] if image_name.endswith("_image") else image_name
    flash_stem = flash_name[:-6] if flash_name.endswith("_image") else flash_name

    native.genrule(
        name = image_name,
        srcs = [elf_target],
        tools = ["@avr_pigweed_port//:esp32s3_esptool"],
        outs = ["{}.bin".format(image_stem)],
        cmd = "$(location @avr_pigweed_port//:esp32s3_esptool) --chip esp32s3 elf2image --flash-mode dio --flash-freq 80m --flash-size 16MB -o $@ $(location {})".format(elf_target),
    )

    info_srcs = []
    if info_name != None:
        native.genrule(
            name = info_name,
            srcs = [":{}".format(image_name)],
            tools = [
                "@avr_pigweed_port//:esp32s3_esptool",
                "@avr_pigweed_port//tools/bazel:validate_esp32s3_image_size",
            ],
            outs = ["{}.txt".format(info_name)],
            cmd = "$(location @avr_pigweed_port//tools/bazel:validate_esp32s3_image_size) $(location :{}) 3145728 && $(location @avr_pigweed_port//:esp32s3_esptool) --chip esp32s3 image-info $(location :{}) > $@ && test -s $@".format(image_name, image_name),
        )
        info_srcs = [":{}".format(info_name)]

    native.genrule(
        name = flash_name,
        srcs = [
            "@avr_pigweed_port//:esp32s3_nano_bootloader_image",
            "@avr_pigweed_port//:esp32s3_nano_partition_table",
            ":{}".format(image_name),
            "@avr_pigweed_port//:esp32s3_nano_boot_app0",
            "@avr_pigweed_port//:esp32s3_nano_recovery_firmware",
        ] + info_srcs,
        tools = ["@avr_pigweed_port//:esp32s3_esptool"],
        outs = ["{}.bin".format(flash_stem)],
        cmd = "$(location @avr_pigweed_port//:esp32s3_esptool) --chip esp32s3 merge-bin -o $@ --pad-to-size 16MB --flash-mode keep --flash-freq keep --flash-size keep 0x0 $(location @avr_pigweed_port//:esp32s3_nano_bootloader_image) 0x8000 $(location @avr_pigweed_port//:esp32s3_nano_partition_table) 0xe000 $(location @avr_pigweed_port//:esp32s3_nano_boot_app0) 0xf70000 $(location @avr_pigweed_port//:esp32s3_nano_recovery_firmware) 0x10000 $(location :{})".format(image_name),
    )
