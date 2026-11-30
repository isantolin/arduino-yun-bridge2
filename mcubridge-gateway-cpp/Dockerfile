# syntax=docker/dockerfile:1.7
# Multi-stage production OCI image for the standalone Pigweed Linux Gateway
# (ADR-0003 / ADR-0007).
#
# Build from repository root (required for MODULE.bazel, third_party/pigweed,
# tools/bazel, and tools/protocol):
#   docker build -f mcubridge-gateway-cpp/Dockerfile -t mcubridge-gateway:latest .

FROM debian:bookworm-slim AS builder

ARG BAZELISK_VERSION=v1.31.0
ARG BAZELISK_SHA256_AMD64=37c6c243a5a0d2cb6a16a74012c108c47ae9eb5c0455251881e66e7f393a4ce1
ARG BAZELISK_SHA256_ARM64=202bd85dfd6b427187ffa0cf4892dbae7796ddd37a66f69c75519260492c4aaf
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential \
      ca-certificates \
      curl \
      libssl-dev \
      patch \
      python3 \
    && rm -rf /var/lib/apt/lists/* \
    && arch="$(dpkg --print-architecture)" \
    && case "${arch}" in \
         amd64) bazelisk_sha256="${BAZELISK_SHA256_AMD64}" ;; \
         arm64) bazelisk_sha256="${BAZELISK_SHA256_ARM64}" ;; \
         *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/bazel \
      "https://github.com/bazelbuild/bazelisk/releases/download/${BAZELISK_VERSION}/bazelisk-linux-${arch}" \
    && echo "${bazelisk_sha256}  /usr/local/bin/bazel" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/bazel

WORKDIR /src
COPY .bazelignore .bazelrc BUILD.bazel MODULE.bazel /src/
COPY third_party/pigweed /src/third_party/pigweed
# The AVR port is a local Bzlmod dependency of the root workspace.
COPY third_party/avr_pigweed_port /src/third_party/avr_pigweed_port
COPY tools/bazel /src/tools/bazel
COPY tools/protocol /src/tools/protocol
COPY mcubridge-gateway-cpp /src/mcubridge-gateway-cpp

RUN bazel build -c opt //mcubridge-gateway-cpp:mcubridge-gateway-cpp \
    && install -D -m 0755 \
      bazel-bin/mcubridge-gateway-cpp/mcubridge-gateway-cpp \
      /out/bin/mcubridge-gateway-cpp \
    && strip --strip-unneeded /out/bin/mcubridge-gateway-cpp \
    && bazel shutdown

FROM debian:bookworm-slim AS runtime

ARG IMAGE_SOURCE="https://github.com/isantolin/arduino-yun-bridge2"
LABEL org.opencontainers.image.title="mcubridge-gateway-cpp" \
      org.opencontainers.image.description="Standalone Pigweed C++20 mTLS 1.3 Gateway for Arduino MCU Bridge 2" \
      org.opencontainers.image.source="${IMAGE_SOURCE}" \
      org.opencontainers.image.licenses="GPL-2.0-or-later"

ENV DEBIAN_FRONTEND=noninteractive \
    MCUBRIDGE_GATEWAY_PORT=8443

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      libssl3 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 mcubridge \
    && useradd --system --uid 10001 --gid mcubridge \
      --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin mcubridge \
    && install -d -o root -g mcubridge -m 0750 /etc/mcubridge-gateway \
    && install -d -o mcubridge -g mcubridge -m 0700 /var/lib/mcubridge-gateway

COPY --from=builder /out/bin/mcubridge-gateway-cpp /usr/local/bin/mcubridge-gateway-cpp

USER mcubridge:mcubridge
WORKDIR /var/lib/mcubridge-gateway

EXPOSE 8443/tcp
STOPSIGNAL SIGTERM

# Verify the gateway TCP listener socket is active in TCP_LISTEN (0x0A) without
# triggering noisy unauthenticated TLS handshake failures in the gateway logs.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD sh -c 'hex=$(printf "%04X" "${MCUBRIDGE_GATEWAY_PORT:-8443}"); grep -qis ":${hex} .* 0A " /proc/net/tcp /proc/net/tcp6'

ENTRYPOINT ["/usr/local/bin/mcubridge-gateway-cpp"]
CMD ["--cert", "/etc/mcubridge-gateway/gateway.crt", \
     "--key", "/etc/mcubridge-gateway/gateway.key", \
     "--client-ca", "/etc/mcubridge-gateway/clients-ca.crt", \
     "--acl", "/etc/mcubridge-gateway/gateway.acl", \
     "--staging-dir", "/var/lib/mcubridge-gateway", \
     "--bind", "*", \
     "--port", "8443"]