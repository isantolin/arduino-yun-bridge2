package(default_visibility = ["//visibility:public"])

# Official Arduino hardware-independent API (LGPL-2.1-or-later).
# The SAMD core consumes this API from cores/arduino/api; Bazel models the
# upstream repository directly and does not maintain a local source mirror.
cc_library(
    name = "arduino_core_api",
    srcs = glob(["api/*.cpp"]),
    hdrs = glob(["api/*.h"]),
    copts = ["-std=c++11"],
    includes = ["api"],
    include_prefix = "api",
)
