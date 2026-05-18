"""In-memory transport that mimics the firmware for development.

Useful when the UI is launched without an Arduino plugged in. Every
command is logged at INFO level; motion commands update a fake position
counter so the UI's position-tracking widgets behave plausibly.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Final

log = logging.getLogger(__name__)


class StubTransport:
    is_stub: Final[bool] = True

    def __init__(self) -> None:
        self._pos: int = 0
        self._enabled: bool = False
        self._ms: int = 16
        self._dir_reverse: bool = False
        self._max_speed: int = 2000
        self._accel: int = 4000
        # UART-mode mirror state
        self._uart_mode: bool = False
        self._rms_current: int = 500
        self._idle_pct: int = 50
        self._stealth: bool = True

    # ------------------------------------------------------------------ generic

    async def send(self, cmd: str) -> str:
        """Accept a raw command line; mirror the firmware's "OK <...>" reply.

        Mainly used by the renderer's ``push_cmd`` path so that DB-driven
        commands (``EN 1``, ``MS 16``, ``RT_ACC 4000``…) work without
        special-casing.
        """
        log.info("[STUB] %s", cmd)
        head, *rest = cmd.split()
        arg = rest[0] if rest else ""
        if head == "EN":
            self._enabled = arg == "1"
            return "OK"
        if head == "MS":
            self._ms = int(arg)
            return "OK"
        if head == "DIR":
            self._dir_reverse = arg == "1"
            return "OK"
        if head in ("SPD", "RT_SPD"):
            self._max_speed = int(arg)
            return "OK"
        if head in ("ACC", "RT_ACC"):
            self._accel = int(arg)
            return "OK"
        if head == "ZERO":
            self._pos = 0
            return "OK"
        if head == "POS?":
            return f"OK {self._pos}"
        if head == "PING":
            return "OK PONG"
        if head == "UART":
            self._uart_mode = arg == "1"
            return "OK"
        if head == "UART?":
            return f"OK {1 if self._uart_mode else 0}"
        if head == "CUR":
            if not self._uart_mode:
                return "ERR UART mode off"
            self._rms_current = int(arg)
            return "OK"
        if head == "IHOLD":
            if not self._uart_mode:
                return "ERR UART mode off"
            self._idle_pct = max(0, min(100, int(arg)))
            return "OK"
        if head == "STEALTH":
            if not self._uart_mode:
                return "ERR UART mode off"
            self._stealth = arg == "1"
            return "OK"
        if head == "DRV?":
            if not self._uart_mode:
                return "ERR UART mode off"
            return "OK 0"
        if head == "STEP":
            delta = int(arg)
            self._pos += -delta if self._dir_reverse else delta
            return "OK 0"
        if head == "MOVE":
            target = int(arg)
            self._pos = -target if self._dir_reverse else target
            return "OK"
        return "OK"

    # ------------------------------------------------------------------ typed

    async def step(self, delta: int) -> int:
        await self.send(f"STEP {int(delta)}")
        return self._pos

    async def move_to(self, target: int) -> None:
        await self.send(f"MOVE {int(target)}")

    async def enable(self, on: bool) -> None:
        await self.send(f"EN {1 if on else 0}")

    async def microstepping(self, mode: int) -> None:
        await self.send(f"MS {int(mode)}")

    async def direction(self, reverse: bool) -> None:
        await self.send(f"DIR {1 if reverse else 0}")

    async def set_speed(self, value: int, *, live: bool = False) -> None:
        await self.send(f"{'RT_SPD' if live else 'SPD'} {int(value)}")

    async def set_acceleration(self, value: int, *, live: bool = False) -> None:
        await self.send(f"{'RT_ACC' if live else 'ACC'} {int(value)}")

    async def zero(self) -> None:
        await self.send("ZERO")

    async def position(self) -> int:
        await self.send("POS?")
        return self._pos

    async def ping(self) -> str:
        return await self.send("PING")

    # --- UART mode ---

    async def uart_mode(self, on: bool) -> None:
        await self.send(f"UART {1 if on else 0}")

    async def uart_status(self) -> int:
        reply = await self.send("UART?")
        parts = reply.split()
        return int(parts[1]) if len(parts) >= 2 else 0

    async def set_current(self, milliamps: int) -> None:
        await self.send(f"CUR {int(milliamps)}")

    async def set_idle_current_pct(self, percent: int) -> None:
        await self.send(f"IHOLD {int(percent)}")

    async def stealthchop(self, on: bool) -> None:
        await self.send(f"STEALTH {1 if on else 0}")

    async def driver_status(self) -> int:
        reply = await self.send("DRV?")
        parts = reply.split()
        return int(parts[1], 16) if len(parts) >= 2 else 0

    async def close(self) -> None:
        await asyncio.sleep(0)
