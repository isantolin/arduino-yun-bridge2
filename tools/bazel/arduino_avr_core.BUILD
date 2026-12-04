load("@rules_cc//cc:defs.bzl", "cc_library")

package(default_visibility = ["//visibility:public"])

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
        "cores/arduino/wiring_pulse.S",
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
        "F_CPU=16000000L",
    ],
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
