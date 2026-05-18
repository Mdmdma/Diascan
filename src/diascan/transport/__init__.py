"""Host-side serial transport for the Diascan rig.

Two interchangeable backends implement :class:`TransportProtocol`:

* :class:`~diascan.transport.serial_transport.SerialTransport` — real
  pyserial connection to an Arduino flashed with the firmware in
  ``firmware/``.
* :class:`~diascan.transport.stub_transport.StubTransport` — in-memory
  fake that lets the UI run on a dev machine with no Arduino attached.

Pick one via :func:`open_transport` — it falls back to the stub when the
serial port cannot be opened, so the UI never has to branch.

The wire protocol is documented in ``transport/CLAUDE.md``.
"""
from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from .stub_transport import StubTransport

log = logging.getLogger(__name__)


@runtime_checkable
class TransportProtocol(Protocol):
    """Surface shared by real and stub transports."""

    is_stub: bool

    async def send(self, cmd: str) -> str: ...
    async def step(self, delta: int) -> int: ...
    async def move_to(self, target: int) -> None: ...
    async def enable(self, on: bool) -> None: ...
    async def microstepping(self, mode: int) -> None: ...
    async def direction(self, reverse: bool) -> None: ...
    async def set_speed(self, value: int, *, live: bool = False) -> None: ...
    async def set_acceleration(self, value: int, *, live: bool = False) -> None: ...
    async def zero(self) -> None: ...
    async def position(self) -> int: ...
    async def ping(self) -> str: ...
    async def close(self) -> None: ...
    # --- TMC2208 UART mode (opt-in) ---
    async def uart_mode(self, on: bool) -> None: ...
    async def uart_status(self) -> int: ...
    async def set_current(self, milliamps: int) -> None: ...
    async def set_idle_current_pct(self, percent: int) -> None: ...
    async def stealthchop(self, on: bool) -> None: ...
    async def driver_status(self) -> int: ...


def open_transport(port: str | None, baud: int = 115200) -> TransportProtocol:
    """Return a real transport for ``port`` or a stub if the port is unusable.

    The factory deliberately swallows ``serial.SerialException`` and
    returns a stub: the UI should run with or without hardware.
    """
    if not port:
        log.info("no serial port set — running in stub mode")
        return StubTransport()
    try:
        from .serial_transport import SerialTransport

        return SerialTransport(port=port, baud=baud)
    except Exception as exc:  # noqa: BLE001 - intentional fallback
        log.warning("failed to open serial port %s (%s) — using stub", port, exc)
        return StubTransport()


__all__ = ["TransportProtocol", "StubTransport", "open_transport"]
