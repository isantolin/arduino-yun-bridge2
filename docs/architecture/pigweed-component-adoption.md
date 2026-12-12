# Pigweed component adoption and underutilization

**Snapshot:** Bridge PR #180 head after sequential transfer-client lifecycle coverage; AVR Port main at the submodule revision pinned by Bridge.

These are adoption estimates, not code-coverage percentages. Production means an operation is reached by normal firmware, daemon, or Gateway product flows. Tests and compile probes are shown separately so they do not inflate product adoption.

| Component | Production adoption | Evidence / classification |
|---|---:|---|
| `pw_crypto` facade | **20% of its current facade families** | SHA-256 is selected through wolfCrypt and exercised by the Bridge POST known-answer test. HMAC, HKDF, and ChaCha20-Poly1305 remain wolfCrypt-native because the pinned Pigweed revision has no equivalent public facades. |
| `pw_crypto_avr` | **0%** | Independent AVR Port SHA-256 backend used by its on-device test runner; not linked into Bridge firmware. |
| `pw_ring_buffer` | **0%** | AVR Port test-runner utility only. No firmware or Gateway event path currently requires this container. |
| `pw_base64` | **0%** | Exercised by AVR Port tests and exported as a general-purpose Arduino utility; no current Bridge product path calls it. |
| MCU `pw_transfer::Client` | **0% of normal product payload operations** | Public API retained for symmetric MCU-initiated transfers. CI starts two real `Read(1)` operations sequentially, polls the existing cooperative thread, cancels both, verifies both completion callbacks, and proves the client role can be reused; this remains lifecycle coverage, not successful data exchange with a live Gateway. |
| `pw_transfer` overall | **High / active** | MCU upload server resource, Gateway server resources, and daemon transfer flows are in use. The MCU Client is the unused product direction. |
| `pw_metric` | **High / active** | Bridge frames, safe-state events, timing/memory and transfer outcomes are instrumented; Gateway has transfer/session metrics. |

## Decisions

- Do not add `pw_ring_buffer` or Base64 work to production merely to increase usage percentages. Keep these utilities in tests or as optional public API.
- Keep the standalone `pw_crypto_avr` backend in the Port's independent test configuration. Do not link it with Bridge's wolfCrypt provider.
- Route Pigweed's SHA-256 facade through the existing Bridge wolfCrypt target. Do not recreate SHA-256, HMAC, HKDF, or AEAD.
- Preserve the MCU `pw_transfer::Client` public API and exercise its real start/cancel and sequential-reuse lifecycle on the existing `Thread<1, 1>`. The host test deliberately cancels before retry timeout because it has no live remote Gateway.
- Do not add workers, timers, threads, alternate transfer backends, or persistent MCU storage to improve these figures.

Percentages should be revised only when product call sites or runtime flow change; adding tests alone does not count as production adoption.
