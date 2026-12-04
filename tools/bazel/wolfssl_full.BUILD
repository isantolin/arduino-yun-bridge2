load("@rules_cc//cc:defs.bzl", "cc_library")

# Full upstream wolfSSL source tree. The MCU keeps its separate Arduino
# wolfCrypt-only target; this target supplies TLS 1.3 and X.509 to Linux.
cc_library(
    name = "wolfssl_tls",
    srcs = glob([
        "src/*.c",
        "wolfcrypt/src/*.c",
    ]),
    hdrs = glob(["wolfssl/**/*.h"]),
    includes = ["."],
    defines = [
        "WOLFSSL_TLS13",
        "OPENSSL_EXTRA",
        "WOLFSSL_ALT_NAMES",
        "HAVE_TLS_EXTENSIONS",
        "HAVE_SUPPORTED_CURVES",
        "HAVE_ECC",
        "HAVE_AESGCM",
        "HAVE_HKDF",
        "WOLFSSL_HKDF",
        "WOLFSSL_SHA512",
    ],
    visibility = ["//visibility:public"],
)
