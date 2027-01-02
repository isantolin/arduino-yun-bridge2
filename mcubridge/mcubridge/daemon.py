#!/usr/bin/env python3
"""Async orchestrator for the Arduino MCU Bridge v2 daemon.

This module contains the main entry point and orchestration logic for the
MCU Bridge daemon, which manages communication between OpenWrt Linux and
the Arduino MCU over serial and CLOUD.

[SIL-2 COMPLIANCE]
The daemon implements robust error handling:
- Deterministic startup (Fail-Fast on missing deps)
- Task supervision with automatic restart and backoff
- Fatal exception handling for unrecoverable serial errors
- Graceful shutdown on SIGTERM/SIGINT
- Status file cleanup on exit

Architecture:
    main() -> BridgeService -> TaskGroup
        ├── serial-link (SerialTransport)
        ├── cloud-link (cloud_task)
        ├── status-writer (status_writer)
        ├── metrics-publisher (publish_metrics)
        ├── bridge-snapshots (optional)
        ├── watchdog (optional)
"""

import asyncio
import sys

import structlog
import tenacity
import typer
import uvloop

from mcubridge.config.logging import configure_logging
from mcubridge.config.settings import (
    get_config_source,
    load_runtime_config,
)
from mcubridge.protocol.protocol import DEFAULT_SERIAL_SHARED_SECRET
from mcubridge.security.security import verify_crypto_integrity
from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import RuntimeState, create_runtime_state
from mcubridge.transport.serial import SerialTransport

logger = structlog.get_logger("mcubridge")
cli = typer.Typer(description="Arduino MCU Bridge v2 Daemon", add_completion=False)


def run_daemon() -> None:
    """Core daemon execution lifecycle. [SIL-2]"""
    service: BridgeService | None = None
    state: RuntimeState | None = None

    try:
        config = load_runtime_config()
        configure_logging(config)
        if not verify_crypto_integrity():
            logger.critical("CRYPTOGRAPHIC INTEGRITY CHECK FAILED! Aborting for security.")
            sys.exit(1)

        state = create_runtime_state(config)
        state.config_source = get_config_source()

        # [SIL-2] Strict Mode Security Gate
        if config.serial_shared_secret == DEFAULT_SERIAL_SHARED_SECRET:
            config.cloud_enabled = False
            logger.error("STRICT MODE: Cloud transport has been DISABLED for security.")
        elif not config.serial_shared_secret:
            # Only reachable with allow_insecure_link (validate_config rejects it otherwise).
            config.cloud_enabled = False
            logger.error(
                "INSECURE LINK: serial_shared_secret is empty (allow_insecure_link); the MCU link is "
                "unauthenticated and unencrypted. Cloud transport has been DISABLED."
            )

        # 1. Create Serial Transport
        serial_transport = SerialTransport(config, state, None)

        # 2. Create Service and link transport
        service = BridgeService(config, state, serial_transport)
        serial_transport.service = service

        if config.serial_shared_secret:
            logger.info("Security check passed: Shared secret is configured.")

        # [SIL-2] Unified entry point via asyncio.Runner (Python 3.11+)
        # This handles signal registration and loop lifecycle deterministically.
        with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
            runner.run(service.run())

    except KeyboardInterrupt:
        logger.info("Daemon interrupted by user.")
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        tenacity.RetryError,
    ) as exc:
        logger.critical("Fatal error", error=str(exc), exc_info=not isinstance(exc, RuntimeError))
        sys.exit(1)
    except ExceptionGroup as exc_group:
        handled, unhandled = exc_group.split(
            (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                tenacity.RetryError,
            )
        )
        if handled is None:
            raise
        for exc in handled.exceptions:
            logger.critical("Fatal grouped error", error=str(exc), exc_info=True)
        if unhandled is not None:
            raise unhandled from exc_group
        sys.exit(1)
    finally:
        if service is not None:
            service.cleanup()
        elif state is not None:
            state.cleanup()


@cli.command()
def main() -> None:
    """CLI entry point for mcubridge daemon."""
    run_daemon()


def app(args: list[str] | None = None) -> None:
    """CLI entry point wrapper for mcubridge daemon."""
    if args:
        cli(args)
    else:
        run_daemon()


if __name__ == "__main__":
    app()
