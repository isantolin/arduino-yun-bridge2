"""High-level SPI abstraction for MCU Bridge client."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from mcubridge.protocol import mcu_wire_pb2
from .client import GatewayClient
from .protocol import SpiBitOrder, SpiDataMode

SpiBuffer = bytes | bytearray | Sequence[int]


class SpiDevice:
    """A high-level SPI device interface interacting directly with GatewayClient.

    Handles automatic initialization (begin/end) and provides a clean
    API for full-duplex transfers.
    """

    def __init__(
        self,
        stub: GatewayClient,
        frequency: int = 4000000,
        bit_order: SpiBitOrder = SpiBitOrder.SPI_BIT_ORDER_MSB_FIRST,
        mode: SpiDataMode = SpiDataMode.SPI_DATA_MODE_0,
    ) -> None:
        self._stub = stub
        self.frequency = frequency
        self.bit_order = bit_order
        self.mode = mode
        self.is_active = False

    async def __aenter__(self) -> SpiDevice:
        """Enter context: begin SPI session."""
        await self.begin()
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit context: end SPI session."""
        await self.end()

    async def begin(self) -> None:
        """Initialize the SPI bus on the MCU."""
        if self.is_active:
            return
        # The MCU only clocks bytes after SpiService/Begin; without it every
        # transfer returns an empty buffer.
        await self._stub.SpiBegin(mcu_wire_pb2.SubscribeRequest())
        cfg = mcu_wire_pb2.SpiConfig(
            frequency=self.frequency,
            bit_order=mcu_wire_pb2.SpiBitOrder.Value(self.bit_order.name),
            data_mode=mcu_wire_pb2.SpiDataMode.Value(self.mode.name),
        )
        await self._stub.SpiConfigure(cfg)
        self.is_active = True

    async def end(self) -> None:
        """Deinitialize the SPI bus on the MCU."""
        if self.is_active:
            await self._stub.SpiEnd(mcu_wire_pb2.SubscribeRequest())
        self.is_active = False

    async def transfer(self, data: SpiBuffer) -> bytes:
        """Perform a full-duplex SPI transfer."""
        if not self.is_active:
            await self.begin()

        payload = cast(bytes, data) if isinstance(data, (bytes, bytearray)) else bytes(data)

        resp = await self._stub.SpiTransfer(mcu_wire_pb2.SpiTransfer(data=payload))
        return resp.data
