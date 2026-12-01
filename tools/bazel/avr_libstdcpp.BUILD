load("@rules_cc//cc:defs.bzl", "cc_library")

cc_library(
    name = "avr_libstdcpp",
    hdrs = glob([
        "include/**",
        "gcc15/include/**",
    ]),
    srcs = [
        "gcc15/src/functexcept.cc",
    ],
    copts = [
        "-std=gnu++17",
        "-fno-exceptions",
        "-fno-rtti",
        "-fno-threadsafe-statics",
    ],
    includes = [
        "include",
        "gcc15/include",
    ],
    visibility = ["//visibility:public"],
)
