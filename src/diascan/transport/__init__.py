"""Host-side serial transport for the Diascan rig.

Two interchangeable backends implement :class:`TransportProtocol`:

* :class:`~diascan.transport.serial_transport.SerialTransport` — real
  pyserial connection to an Arduino flashed with the firmware in
  ``firmware/``.
* :class:`~diascan.transport.stub_transport.StubTransport` — in-memory
  fake that lets the UI run on a dev machine with no Arduino attached.

Pick one via :func:`open_transport` — it falls back to the stub when the
serial port cannot be opened, so the UI never has to branch.

This module also exposes :func:`list_arduino_ports`, :func:`probe_port`,
and :func:`autodetect_arduino` for VID-based + PING-probe Arduino
discovery. See :func:`autodetect_arduino` for the policy.

The wire protocol is documented in ``transport/CLAUDE.md``.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .stub_transport import StubTransport

log = logging.getLogger(__name__)

# USB VIDs of devices that *might* be running our firmware. The list
# covers genuine Arduinos plus the common CH340/FTDI/CP210x clone
# bridges used on no-name Uno-compatible boards. We deliberately do NOT
# filter on PID, because clone boards mix-and-match Uno/Nano/Mega
# product IDs freely. The PING probe is the authoritative check.
KNOWN_USB_VIDS: frozenset[int] = frozenset({
    0x2341,  # Arduino LLC
    0x2A03,  # Arduino SRL (legacy "arduino.org" boards)
    0x1A86,  # WCH (CH340/CH341, the most common clone bridge)
    0x0403,  # FTDI (older Uno clones using FT232RL)
    0x10C4,  # Silicon Labs (CP210x — Nano clones often)
    0x239A,  # Adafruit (Metro 328 etc.)
    0x16C0,  # V-USB / Teensy ranges
})


@dataclass(frozen=True)
class ArduinoCandidate:
    """A serial port that *looks* like it might be running our firmware.

    The label is a human-friendly string for the dropdown
    (``"/dev/ttyACM0 (Arduino Uno)"``); ``device`` is the underlying
    path that gets passed to pyserial.
    """
    device: str
    label: str
    vid: int | None
    pid: int | None


def list_arduino_ports() -> list[ArduinoCandidate]:
    """Return ports whose USB VID is in :data:`KNOWN_USB_VIDS`.

    This is cheap (no port opens) and runs every time the dropdown is
    rebuilt. It eliminates motherboard fake-serial entries
    (``/dev/ttyS*`` etc.) and lets the user see only USB devices that
    plausibly host an Arduino-class board.
    """
    from serial.tools import list_ports  # type: ignore[import-untyped]

    out: list[ArduinoCandidate] = []
    for p in list_ports.comports():
        if p.vid is None or p.vid not in KNOWN_USB_VIDS:
            continue
        # Prefer the manufacturer/product strings when available; fall
        # back to the bare description. Trim verbosity.
        descriptor = p.product or p.description or p.manufacturer or ""
        label = f"{p.device} ({descriptor})" if descriptor and descriptor != "n/a" else p.device
        out.append(ArduinoCandidate(device=p.device, label=label,
                                    vid=p.vid, pid=p.pid))
    return out


async def probe_port(
    device: str, *,
    baud: int = 115200,
    settle: float = 2.0,
    ping_timeout: float = 2.0,
) -> bool:
    """Open ``device``, wait for the Arduino to boot, ``PING``, expect ``OK PONG``.

    Opening pyserial on Linux asserts DTR by default, which resets the
    Arduino. Optiboot then waits ~1 s for an upload signal before handing
    off to the sketch — any ``PING`` sent inside that window gets consumed
    by the bootloader as junk and never produces a reply. The ``settle``
    sleep waits that out before the actual PING.

    Opens and closes the port; do not call against a port the UI is
    already using (it will collide with the transport's reader).
    """
    from .serial_transport import SerialTransport

    try:
        t = SerialTransport(device, baud=baud, timeout=0.4,
                            cmd_timeout=ping_timeout + 0.5)
    except Exception:  # noqa: BLE001 — bad device path, perms, etc.
        return False
    try:
        await asyncio.sleep(settle)
        reply = await asyncio.wait_for(t.ping(), timeout=ping_timeout)
    except (TimeoutError, Exception):  # noqa: BLE001
        return False
    finally:
        try:
            await t.close()
        except Exception:  # noqa: BLE001
            pass
    return reply == "OK PONG"


async def autodetect_arduino(*, probe: bool = True) -> ArduinoCandidate | None:
    """Find the single serial port hosting our firmware, if any.

    Policy:

    * Filter by USB VID (cheap). If **zero** candidates remain, return
      None.
    * If **one** candidate remains, return it. ``probe=False`` returns
      it without opening the port; ``probe=True`` PING-probes it first
      and returns None if the probe fails.
    * If **two or more** candidates remain, PING-probe each in
      sequence (regardless of ``probe`` arg, because we *must*
      disambiguate). Return the first one that responds, or None.
    """
    candidates = list_arduino_ports()
    if not candidates:
        return None
    if len(candidates) == 1 and not probe:
        return candidates[0]
    for cand in candidates:
        if await probe_port(cand.device):
            return cand
    return None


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
