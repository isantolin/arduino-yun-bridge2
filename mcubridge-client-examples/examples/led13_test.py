#!/usr/bin/env python3
"""Example: Test generic pin control using direct GatewayClient Publish calls."""

from __future__ import annotations

import asyncio
from typing import Annotated

import structlog
import typer
from mcubridge_client import mcu_wire_pb2
from mcubridge_client.cli import DEVICE_ID_OPTION, HOST_OPTION, PORT_OPTION, bridge_session, configure_logging

configure_logging()
logger = structlog.get_logger(__name__)


async def run_test(
    led_builtin_pin: int,
    host: str | None = None,
    port: int | None = None,
    device_id: str | None = None,
) -> None:

    async with bridge_session(host=host, port=port, device_id=device_id) as (_channel, stub):
        logger.info("--- Starting LED Pin Control Test ---")

        logger.info("Turning built-in LED state", pin=led_builtin_pin, state="ON")
        await stub.DigitalWrite(mcu_wire_pb2.DigitalWrite(pin=led_builtin_pin, value=1))
        await asyncio.sleep(2)

        logger.info("Turning built-in LED state", pin=led_builtin_pin, state="OFF")
        await stub.DigitalWrite(mcu_wire_pb2.DigitalWrite(pin=led_builtin_pin, value=0))
        await asyncio.sleep(2)

    logger.info("--- LED Test Complete ---")
    logger.info("Done.")


def main(
    led_builtin_pin: int,
    host: str | None = None,
    port: int | None = None,
    device_id: str | None = None,
) -> None:
    asyncio.run(run_test(led_builtin_pin, host, port, device_id))


cli = typer.Typer(
    description="Test generic pin control using direct GatewayClient through Gateway.",
    add_completion=False,
)


@cli.command()
def cli_main(
    led_builtin_pin: Annotated[int, typer.Option("--pin", description="Pin number from the target core's LED_BUILTIN")],
    host: Annotated[str | None, HOST_OPTION] = None,
    port: Annotated[int | None, PORT_OPTION] = None,
    device_id: Annotated[str | None, DEVICE_ID_OPTION] = None,
) -> None:
    main(led_builtin_pin, host, port, device_id)


if __name__ == "__main__":
    cli()
