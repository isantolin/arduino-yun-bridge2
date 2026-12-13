load("@rules_cc//cc:defs.bzl", "cc_library")

package(default_visibility = ["//visibility:public"])

# toolchains_avr 0.1.2 leaves preprocess-assemble (.S) bound to DUMMY_GCC_TOOL.
# Stage wiring_pulse.S with a .c extension and pass -x assembler-with-cpp so
# Bazel routes it through the configured c-compile (avr-gcc) action.
genrule(
    name = "wiring_pulse_asm_src",
    srcs = ["cores/arduino/wiring_pulse.S"],
    outs = ["wiring_pulse_asm.c"],
    cmd = "cp $< $@",
)

cc_library(
    name = "wiring_pulse_asm",
    srcs = [":wiring_pulse_asm_src"],
    hdrs = glob([
        "cores/arduino/**/*.h",
        "variants/mega/**/*.h",
    ]),
    includes = [
        "cores/arduino",
        "variants/mega",
    ],
    defines = [
        "ARDUINO=10819",
        "ARDUINO_ARCH_AVR",
        "ARDUINO_AVR_MEGA2560",
    ],
    copts = [
        "-x",
        "assembler-with-cpp",
        "-w",
    ],
)

# Official ArduinoCore-avr 1.8.8 for the ATmega2560. USB-only sources and the
# Arduino heap allocator override are excluded from the Bridge firmware.
cc_library(
    name = "core",
    srcs = [
        "cores/arduino/HardwareSerial.cpp",
        "cores/arduino/HardwareSerial0.cpp",
        "cores/arduino/HardwareSerial1.cpp",
        "cores/arduino/HardwareSerial2.cpp",
        "cores/arduino/HardwareSerial3.cpp",
        "cores/arduino/Print.cpp",
        "cores/arduino/Stream.cpp",
        "cores/arduino/Tone.cpp",
        "cores/arduino/WInterrupts.c",
        "cores/arduino/WMath.cpp",
        "cores/arduino/WString.cpp",
        "cores/arduino/hooks.c",
        "cores/arduino/wiring.c",
        "cores/arduino/wiring_analog.c",
        "cores/arduino/wiring_digital.c",
        "cores/arduino/wiring_pulse.c",
        "cores/arduino/wiring_shift.c",
    ],
    hdrs = glob([
        "cores/arduino/**/*.h",
        "variants/mega/**/*.h",
    ]),
    includes = [
        "cores/arduino",
        "variants/mega",
    ],
    defines = [
        "ARDUINO=10819",
        "ARDUINO_ARCH_AVR",
        "ARDUINO_AVR_MEGA2560",
    ],
    deps = [":wiring_pulse_asm"],
    copts = ["-w"],
)

filegroup(
    name = "arduino_main",
    srcs = ["cores/arduino/main.cpp"],
)

cc_library(
    name = "spi",
    srcs = ["libraries/SPI/src/SPI.cpp"],
    hdrs = ["libraries/SPI/src/SPI.h"],
    includes = ["libraries/SPI/src"],
    deps = [":core"],
    copts = ["-w"],
)

cc_library(
    name = "eeprom",
    hdrs = ["libraries/EEPROM/src/EEPROM.h"],
    includes = ["libraries/EEPROM/src"],
    deps = [":core"],
)

filegroup(
    name = "core_metadata_files",
    srcs = [
        "boards.txt",
        "variants/mega/pins_arduino.h",
        "variants/standard/pins_arduino.h",
    ],
)
