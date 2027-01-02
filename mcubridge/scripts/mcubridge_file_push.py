#!/usr/bin/env python3
"""Modernized File Push utility for MCU Bridge (SIL-2)."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import structlog
import typer
from mcubridge.transport.ubus_client import ubus_call

logger = structlog.get_logger("mcubridge.file-push")
app = typer.Typer(description="Push files to MCU or Linux storage.", add_completion=False)


def push_file_ubus(target_path: str, data: bytes, *, ubus_module: Any = None) -> bool:
    """Attempt file write via OpenWrt UBUS."""
    try:
        ubus_mod = ubus_module if ubus_module is not None else importlib.import_module("ubus")
        try:
            data_str, encoding = data.decode("utf-8"), "utf-8"
        except UnicodeDecodeError as exc:
            logger.debug("Payload is binary; hex encoding for UBUS transmission", error=str(exc))
            data_str, encoding = data.hex(), "hex"
        _, res_dict = ubus_call(
            ubus_mod, "mcubridge", "file_write", {"path": target_path, "data": data_str, "encoding": encoding}
        )
        if res_dict is not None and res_dict.get("status") in ("accepted", "ok"):
            logger.info("File push successful via UBUS", path=target_path, size=len(data))
            return True
        return False
    except (ImportError, OSError, RuntimeError, AttributeError) as exc:
        logger.error("UBUS file push unavailable or failed", path=target_path, error=str(exc))
        return False


def push_file(target_path: str, data: bytes, *, ubus_module: Any = None) -> None:
    """Write file data using native OpenWrt UBUS. [SIL-2]"""
    if not push_file_ubus(target_path, data, ubus_module=ubus_module):
        logger.error("File push failed", path=target_path)
        sys.exit(1)


push_file_handler: Callable[..., None] = push_file


@app.command()
def main(
    source: Annotated[Path, typer.Argument(description="Source file to push")],
    target: Annotated[str, typer.Argument(description="Target path on the bridge")],
    mcu: Annotated[bool, typer.Option(description="Target MCU storage")] = False,
) -> None:
    """Push file data to the bridge via UBUS or local gRPC IPC."""
    if not source.exists() or source.is_dir():
        logger.error("Source file does not exist", source=str(source))
        sys.exit(2)

    clean_target = target.lstrip("/")
    target_path = f"mcu/{clean_target}" if mcu else clean_target
    data = source.read_bytes()
    hexdump = data[:64].hex(" ").upper() + ("..." if len(data) > 64 else "")
    logger.info("Pushing file", target_path=target_path, size=len(data), payload_hex=hexdump)
    push_file_handler(target_path, data)


if __name__ == "__main__":
    app()
