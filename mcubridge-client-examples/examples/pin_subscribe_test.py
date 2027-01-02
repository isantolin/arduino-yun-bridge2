#!/usr/bin/env python3
"""Autonomous Pin Subscription Test for Arduino MCU Bridge."""

from __future__ import annotations

import asyncio
from typing import Annotated

import structlog
import typer
from mcubridge_client import config_schema_pb2, mcu_wire_pb2
from mcubridge_client.cli import DEVICE_ID_OPTION, HOST_OPTION, PORT_OPTION, bridge_session, configure_logging

configure_logging()
logger = structlog.get_logger("pin-subscribe-test")


async def run_test(
    pin: int,
    mode: str,
    interval_ms: int,
    hysteresis: int,
    duration: float,
    host: str | None = None,
    port: int | None = None,
    device_id: str | None = None,
) -> None:
    """Execute autonomous pin subscription test lifecycle."""
    logger.info("--- Starting Pin Subscription Test ---")

    async with bridge_session(host=host, port=port, device_id=device_id) as (_channel, stub):
        mode_upper = mode.upper()
        pb_mode = getattr(config_schema_pb2.PinModeType, f"PIN_{mode_upper}", config_schema_pb2.PinModeType.PIN_INPUT)

        logger.info(
            "Registering pin subscription",
            pin=pin,
            mode=mode_upper,
            interval_ms=interval_ms,
            hysteresis=hysteresis,
        )

        sub_req = mcu_wire_pb2.PinSubscribeRequest(
            pin=pin,
            mode=pb_mode,
            interval_ms=interval_ms,
            hysteresis=hysteresis,
            enabled=True,
        )
        resp = await stub.PinSubscribe(sub_req)
        if not resp.success:
            logger.error("MCU rejected pin subscription", pin=pin)
            raise RuntimeError(f"MCU rejected subscription for pin {pin}")

        logger.info("Subscription active on MCU", pin=resp.pin, success=resp.success)

        logger.info("Observing active subscription window", duration_seconds=duration)
        await asyncio.sleep(duration)

        # Deterministic teardown: Cancel subscription
        logger.info("Cancelling pin subscription", pin=pin)
        unsub_req = mcu_wire_pb2.PinSubscribeRequest(
            pin=pin,
            enabled=False,
        )
        unsub_resp = await stub.PinSubscribe(unsub_req)
        if not unsub_resp.success:
            logger.error("Failed to cancel pin subscription", pin=pin)
            raise RuntimeError(f"Failed to cancel subscription for pin {pin}")

        logger.info("Subscription cancelled successfully", pin=pin)

    logger.info("--- Pin Subscription Test Succeeded ---")


def main(
    pin: int = 13,
    mode: str = "INPUT",
    interval_ms: int = 100,
    hysteresis: int = 1,
    duration: float = 2.0,
    host: str | None = None,
    port: int | None = None,
    device_id: str | None = None,
) -> None:
    """CLI runner entry point."""
    asyncio.run(
        run_test(
            pin=pin,
            mode=mode,
            interval_ms=interval_ms,
            hysteresis=hysteresis,
            duration=duration,
            host=host,
            port=port,
            device_id=device_id,
        )
    )


cli = typer.Typer(
    description="Autonomous hardware pin subscription test via GatewayClient through Gateway.",
    add_completion=False,
)


@cli.command()
def cli_main(
    pin: Annotated[int, typer.Option("--pin", description="Target pin number")] = 13,
    mode: Annotated[str, typer.Option("--mode", description="Pin mode (INPUT, INPUT_PULLUP, OUTPUT)")] = "INPUT",
    interval_ms: Annotated[int, typer.Option("--interval-ms", description="Sampling interval in ms")] = 100,
    hysteresis: Annotated[int, typer.Option("--hysteresis", description="Threshold hysteresis for reporting")] = 1,
    duration: Annotated[float, typer.Option("--duration", description="Observation duration in seconds")] = 2.0,
    host: Annotated[str | None, HOST_OPTION] = None,
    port: Annotated[int | None, PORT_OPTION] = None,
    device_id: Annotated[str | None, DEVICE_ID_OPTION] = None,
) -> None:
    """Execute pin subscription test."""
    main(
        pin=pin,
        mode=mode,
        interval_ms=interval_ms,
        hysteresis=hysteresis,
        duration=duration,
        host=host,
        port=port,
        device_id=device_id,
    )


if __name__ == "__main__":
    cli()
