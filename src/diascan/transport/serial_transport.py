"""pyserial-backed transport for the Diascan firmware.

The firmware's setup-time wire protocol has two response shapes:

* Short commands (``EN``, ``MS``, ``DIR``, ``SPD``, ``ACC``, ``RT_SPD``,
  ``RT_ACC``, ``ZERO``, ``POS?``, ``PING``) reply with one ``OK …`` line
  immediately. We write under a lock and read one line back.

* The long command ``STEP <n> <id>`` returns ``OK <id>`` only *after* the
  move completes. To keep the lock free during the move (so that
  ``RT_SPD``/``RT_ACC`` can be sent mid-step), we:

  1. Spawn a single background reader task on connect.
  2. Tag each in-flight ``STEP`` with a sequence id and register a Future
     keyed by that id.
  3. The reader resolves the Future when it sees the matching ``OK <id>``.

That's the entire concurrency story. One lock around writes, one reader
task that demuxes by id.
"""
from __future__ import annotations

import asyncio
import logging
from itertools import count
from typing import Final

import serial  # type: ignore[import-untyped]

log = logging.getLogger(__name__)

# Sentinel pushed onto the short-command queue when the transport closes,
# so any in-flight `send()` wakes up and raises ConnectionResetError
# rather than hanging forever.
_CLOSED_SENTINEL = object()


class SerialTransport:
    is_stub: Final[bool] = False

    def __init__(
        self, port: str, baud: int = 115200, *,
        timeout: float = 1.0,
        cmd_timeout: float = 3.0,
    ) -> None:
        self._ser = serial.Serial(port, baudrate=baud, timeout=timeout)
        self._lock = asyncio.Lock()
        self._reader_startup = asyncio.Lock()
        # Queue carries either a response line (str) or the close sentinel.
        self._line_queue: asyncio.Queue = asyncio.Queue()
        self._pending: dict[int, asyncio.Future[str]] = {}
        self._seq = count(1)
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False
        # Per-short-command response timeout. If the firmware doesn't
        # answer (e.g. the chip is still in the bootloader window after a
        # DTR-triggered reset), send() raises ConnectionResetError
        # instead of hanging forever on the queue.
        self._cmd_timeout = cmd_timeout

    async def _ensure_reader(self) -> None:
        # Race-guarded: two concurrent send()s mustn't each create a reader.
        async with self._reader_startup:
            if self._reader_task is None or self._reader_task.done():
                self._reader_task = asyncio.create_task(self._read_loop())

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not self._closed:
                line = await loop.run_in_executor(None, self._readline_blocking)
                if line is None or not line:
                    continue
                # Drop unsolicited firmware output:
                #   - `# READY`, `# debug ...` boot/info banners
                #   - anything not a reply word
                # The firmware contract is: every reply to a host command
                # is either bare `OK` or starts with `OK ` / `ERR ` / `ERR`.
                # Match precisely so a hypothetical `OKAY` typo does not
                # silently pass the filter.
                if not (
                    line == "OK"
                    or line.startswith(("OK ", "ERR ", "ERR\t"))
                    or line == "ERR"
                ):
                    log.debug("ignored unsolicited line: %r", line)
                    continue
                # `OK <id>` matched to a pending STEP?
                parts = line.split()
                if len(parts) == 2 and parts[0] == "OK" and parts[1].lstrip("-").isdigit():
                    seq = int(parts[1])
                    fut = self._pending.pop(seq, None)
                    if fut is not None and not fut.done():
                        fut.set_result(line)
                    else:
                        # Stray STEP ack (e.g. STEP was abandoned by MOVE).
                        # Do NOT fall through to the short-command queue —
                        # that would poison the next short reply read.
                        log.debug("ignored stray STEP ack: %r", line)
                    continue
                # otherwise: it's a short-command reply
                await self._line_queue.put(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("reader task died: %s", exc)
            self._fail_pending(ConnectionResetError(f"reader task died: {exc}"))

    def _readline_blocking(self) -> str | None:
        try:
            raw = self._ser.readline()
        except serial.SerialException:
            return None
        if not raw:
            return None
        return raw.decode(errors="replace").strip()

    async def _write(self, cmd: str) -> None:
        await asyncio.get_running_loop().run_in_executor(
            None, self._ser.write, (cmd + "\n").encode()
        )

    # ----------------------------------------------------------------- public

    async def send(self, cmd: str) -> str:
        """Send a short command; await one ``OK …`` line.

        Wakes up with :class:`ConnectionResetError` if the transport closes
        while waiting on the reply queue, or if no reply arrives within
        :attr:`_cmd_timeout` seconds (typically a bootloader-window
        collision after the Arduino just reset). Raises :class:`IOError`
        on ``ERR …`` replies — earlier the raw line would flow back to
        the caller, where e.g. ``position()`` would crash trying to
        ``int()``-parse "ERR STEP already in flight" as the position
        integer. Now the firmware error surfaces cleanly.
        """
        await self._ensure_reader()
        async with self._lock:
            log.debug(">> %s", cmd)
            await self._write(cmd)
            try:
                line = await asyncio.wait_for(
                    self._line_queue.get(), timeout=self._cmd_timeout
                )
            except TimeoutError as exc:
                raise ConnectionResetError(
                    f"no reply within {self._cmd_timeout}s"
                ) from exc
        if line is _CLOSED_SENTINEL:
            raise ConnectionResetError("transport closed")
        if line.startswith("ERR"):
            raise OSError(f"firmware error: {line}")
        log.debug("<< %s", line)
        return line

    async def step(self, delta: int) -> int:
        """Move ``delta`` microsteps (signed); returns the new position."""
        await self._ensure_reader()
        seq = next(self._seq)
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending[seq] = fut
        async with self._lock:
            log.debug(">> STEP %d %d", delta, seq)
            await self._write(f"STEP {int(delta)} {seq}")
        try:
            await fut
        except asyncio.CancelledError:
            self._pending.pop(seq, None)
            raise
        return await self.position()

    async def move_to(self, target: int) -> None:
        """Send an absolute-position target (used by the jog wheel).

        ``MOVE`` causes the firmware to silently abandon any in-flight
        ``STEP``; mirror that on the host by cancelling pending step
        futures, so callers ``await``ing :meth:`step` get a
        :class:`CancelledError` instead of hanging forever.
        """
        if self._pending:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.cancel()
            self._pending.clear()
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
        line = await self.send("POS?")
        parts = line.split()
        return int(parts[1]) if len(parts) >= 2 else 0

    async def ping(self) -> str:
        return await self.send("PING")

    # --- TMC2208 UART mode (opt-in) ---

    async def uart_mode(self, on: bool) -> None:
        await self.send(f"UART {1 if on else 0}")

    async def uart_status(self) -> int:
        line = await self.send("UART?")
        parts = line.split()
        return int(parts[1]) if len(parts) >= 2 else 0

    async def set_current(self, milliamps: int) -> None:
        await self.send(f"CUR {int(milliamps)}")

    async def set_idle_current_pct(self, percent: int) -> None:
        await self.send(f"IHOLD {int(percent)}")

    async def stealthchop(self, on: bool) -> None:
        await self.send(f"STEALTH {1 if on else 0}")

    async def driver_status(self) -> int:
        line = await self.send("DRV?")
        parts = line.split()
        return int(parts[1], 16) if len(parts) >= 2 else 0

    async def close(self) -> None:
        self._closed = True
        self._fail_pending(ConnectionResetError("transport closed"))
        # Wake any in-flight short-command waiter so it doesn't hang.
        # The sentinel is dequeued exactly once per blocked send(); push
        # generously so a queue-of-one-per-caller is still resolvable.
        for _ in range(8):
            self._line_queue.put_nowait(_CLOSED_SENTINEL)
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            self._ser.close()
        except Exception:  # noqa: BLE001
            pass
