load("@rules_cc//cc:defs.bzl", "cc_library")

# MCU wolfCrypt target: only the primitives used by Bridge, with the
# repository-owned no-malloc user settings.
cc_library(
    name = "wolfssl",
    srcs = [
        "wolfcrypt/src/sha256.c",
        "wolfcrypt/src/hmac.c",
        "wolfcrypt/src/kdf.c",
        "wolfcrypt/src/chacha.c",
        "wolfcrypt/src/poly1305.c",
        "wolfcrypt/src/chacha20_poly1305.c",
        "wolfcrypt/src/hash.c",
        "wolfcrypt/src/misc.c",
    ],
    hdrs = glob(["wolfssl/**/*.h"]),
    includes = ["."],
    defines = ["WOLFSSL_USER_SETTINGS"],
    deps = ["@@//mcubridge-library-arduino:wolfssl_user_settings"],
    visibility = ["//visibility:public"],
)

# Linux Gateway uses the same upstream release with a separate full TLS 1.3
# configuration. The MCU's WOLFCRYPT_ONLY settings are not reused here.
cc_library(
    name = "wolfssl_tls",
    srcs = glob(
        [
            "src/*.c",
            "wolfcrypt/src/*.c",
        ],
        # Single-precision architecture implementations are selected by
        # wolfSSL's configure system and some include generated/adjacent C
        # sources directly. This generic Linux build uses the portable TFM
        # implementations instead.
        exclude = ["wolfcrypt/src/sp_*.c"],
    ),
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
