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
        # The Gateway uses stream TLS, not DTLS or the packet sniffer. These
        # translation units are either unrelated or included by ssl.c itself.
        # Single-precision architecture implementations are selected by
        # wolfSSL's configure system; use portable TFM on Linux.
        exclude = [
            "src/bio.c",
            "src/conf.c",
            "src/dtls.c",
            "src/dtls13.c",
            "src/sniffer*.c",
            "wolfcrypt/src/sp_*.c",
            "src/ssl_*.c",
            "src/pk.c",
            "src/pk_ec.c",
            "src/pk_rsa.c",
            "src/x509.c",
            "src/x509_str.c",
            "wolfcrypt/src/evp.c",
            "wolfcrypt/src/evp_pk.c",
            "wolfcrypt/src/asn_orig.c",
            "wolfcrypt/src/asn_tsp.c",
        ],
    ) + ["wolfcrypt/src/sp_int.c"],
    hdrs = glob(["wolfssl/**/*.h"]),
    # These C files are textually included by ssl.c; stage them in the sandbox
    # without compiling them as independent translation units.
    textual_hdrs = glob([
        "src/ssl_*.c",
        "src/bio.c",
        "src/conf.c",
        "src/pk.c",
        "src/pk_ec.c",
        "src/pk_rsa.c",
        "src/x509.c",
        "src/x509_str.c",
        "wolfcrypt/src/evp.c",
        "wolfcrypt/src/evp_pk.c",
        "wolfcrypt/src/asn_orig.c",
        "wolfcrypt/src/asn_tsp.c",
    ]),
    includes = ["."],
    defines = [
        "WOLFSSL_NO_OPTIONS_H",
        "WOLFSSL_TLS13",
        "HAVE_FFDHE_2048",
        "HAVE_SYS_TIME_H",
        "WC_RSA_PSS",
        "WOLFSSL_SP_MATH",
        "NO_DSA",
        "NO_INLINE",
        "OPENSSL_EXTRA",
        "WOLFSSL_ALT_NAMES",
        "HAVE_TLS_EXTENSIONS",
        "HAVE_SUPPORTED_CURVES",
        "HAVE_ECC",
        "ECC_TIMING_RESISTANT",
        "WC_RSA_BLINDING",
        "HAVE_AESGCM",
        "HAVE_HKDF",
        "WOLFSSL_HKDF",
        "WOLFSSL_SHA512",
    ],
    visibility = ["//visibility:public"],
)
