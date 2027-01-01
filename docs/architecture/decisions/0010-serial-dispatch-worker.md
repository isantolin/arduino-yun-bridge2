# ADR-0010: Dispatch MCU Frames Outside the Serial Read Loop

- Status: Proposed
- Date: 2027-01-01
- Decision owners: Repository maintainer

## Context

The daemon awaited every MCU frame handler inside the serial read loop. Handlers can wait for the cloud, for storage, for a process slot, or for an MCU response that only the same read loop can deliver. A slow Gateway stalled serial reception, a full process table blocked the `Poll`/`Kill` frames that would free a slot, and the safe-baudrate fallback could never receive its own reply.

## Decision

1. The read loop decodes, decrypts and routes frames. Each serial session owns one worker that runs handlers in arrival order from a queue of 256 entries.
2. `LinkSync`, `Xoff` and `Xon` stay in the read loop: the first installs the cipher that the next frame needs, the others must act while the worker is busy.
3. When the queue is full, the request completes with `RESOURCE_EXHAUSTED`. Frames without a pending call (console, log-like events) are dropped and logged.
4. A handler error completes the request with `INTERNAL` and keeps the link up.
5. `ProcessService/RunAsync` answers `RESOURCE_EXHAUSTED` at the concurrency limit instead of waiting for a slot.
6. A failed baudrate fallback ends the session, so the reconnect starts again at the safe baudrate.

## Alternatives

- One task per frame: loses ordering and has no bound.
- One queue per service: better isolation, but more state than the observed problems justify.

## Consequences

- Handlers still run one at a time, so a slow handler delays later ones, but no longer reception, RPC responses or flow control.
- Callers of `RunAsync`, including cloud clients, see an immediate rejection where they previously waited.
- No wire change and no migration. Rollback is a revert.

## References

- `mcubridge/mcubridge/transport/serial.py`, `mcubridge/mcubridge/services/runtime.py`
- [ADR-0002](0002-pigweed-hdlc-rpc-migration.md)
