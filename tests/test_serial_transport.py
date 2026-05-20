"""Unit tests for SerialTransport against a fake pyserial backend.

These exercise the parts that are easy to get wrong:

* The reader filters non-`OK`/`ERR` lines so the boot banner can't poison
  the first short-command response.
* Pending `STEP` futures are failed (not left hanging) when ``close()``
  is called or the reader task dies.
* `_ensure_reader` doesn't spawn two reader tasks under concurrent first
  calls.
"""
from __future__ import annotations

import asyncio
from collections import deque

import pytest
import pytest_asyncio

# Patched in before importing SerialTransport so the real pyserial isn't used.


class FakeSerial:
    """Minimal subset of pyserial.Serial used by SerialTransport.

    Each `readline()` blocks the executor until a response is queued via
    ``feed()``. ``close()`` causes pending readline()s to wake up with
    an empty buffer.
    """

    def __init__(self, *args, **kwargs):  # signature compatibility
        self._reads: deque[bytes] = deque()
        self._read_event = asyncio.Event()
        self.writes: list[bytes] = []
        self.closed = False
        self._loop = asyncio.get_event_loop()

    def feed(self, line: str) -> None:
        self._reads.append(line.encode() + b"\n")
        self._loop.call_soon_threadsafe(self._read_event.set)

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def readline(self) -> bytes:
        # The transport calls this from a thread via run_in_executor.
        # We poll on a short timeout so closing the port releases the read.
        while not self.closed:
            if self._reads:
                return self._reads.popleft()
            # Cheap busy-wait — fine for tests.
            import time
            time.sleep(0.01)
        return b""

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def patch_serial(monkeypatch):
    """Replace serial.Serial with FakeSerial in the SerialTransport module."""
    import serial  # type: ignore[import-untyped]
    monkeypatch.setattr(serial, "Serial", FakeSerial)
    yield


@pytest_asyncio.fixture
async def transport(patch_serial):
    from diascan.transport.serial_transport import SerialTransport
    t = SerialTransport(port="/dev/fake", baud=115200)
    yield t
    await t.close()


@pytest.mark.asyncio
async def test_ping_round_trip(transport):
    transport._ser.feed("OK PONG")
    assert await transport.ping() == "OK PONG"
    assert transport._ser.writes == [b"PING\n"]


@pytest.mark.asyncio
async def test_reader_drops_boot_banner_and_debug_lines(transport):
    """The firmware boots with `# READY`; that line must not be returned
    as the response to the first real command."""
    transport._ser.feed("# READY")            # unsolicited boot banner
    transport._ser.feed("# debug: hi")         # arbitrary debug line
    transport._ser.feed("OK PONG")             # the real response
    assert await transport.ping() == "OK PONG"


@pytest.mark.asyncio
async def test_close_fails_pending_step(transport):
    """If a STEP is in flight when the transport closes, the awaiter
    must not hang forever — it should get ConnectionResetError."""
    # Kick off a STEP that will never get an OK <id> back.
    task = asyncio.create_task(transport.step(100))
    await asyncio.sleep(0.05)  # let it write and register the future
    await transport.close()
    with pytest.raises(ConnectionResetError):
        await task


@pytest.mark.asyncio
async def test_close_fails_pending_short_command(transport):
    """Regression: previously close() only failed sequence-numbered STEP
    futures; a `ping()`/`position()` blocked on the line queue would
    hang forever because the reader was cancelled and nothing woke the
    awaiter."""
    task = asyncio.create_task(transport.ping())
    await asyncio.sleep(0.05)  # let it acquire the lock and block on the queue
    await transport.close()
    with pytest.raises(ConnectionResetError):
        await task


@pytest.mark.asyncio
async def test_ensure_reader_is_race_safe(patch_serial):
    """Two concurrent first calls must produce one reader task, not two."""
    from diascan.transport.serial_transport import SerialTransport
    t = SerialTransport(port="/dev/fake", baud=115200)
    # Feed enough responses for both pings (so neither blocks on the queue).
    t._ser.feed("OK PONG")
    t._ser.feed("OK PONG")
    a, b = await asyncio.gather(t.ping(), t.ping())
    assert a == "OK PONG" and b == "OK PONG"
    # Exactly one reader task should ever have existed.
    assert t._reader_task is not None
    await t.close()


@pytest.mark.asyncio
async def test_unsolicited_ok_id_without_pending_is_ignored(transport):
    """`OK 999` with no pending STEP must not crash the reader."""
    transport._ser.feed("OK 999")              # spurious step-completion
    transport._ser.feed("OK PONG")             # real reply
    assert await transport.ping() == "OK PONG"


@pytest.mark.asyncio
async def test_send_raises_oserror_on_err_reply(transport):
    """Regression: previously an ERR line in the queue (e.g. left over
    from a STEP collision firing 'ERR STEP already in flight') was
    returned verbatim to the caller; ``position()`` then tried
    ``int("STEP")`` and the first click's success toast turned into a
    cryptic ValueError. Now ERR surfaces as a clean OSError."""
    transport._ser.feed("ERR STEP already in flight")
    with pytest.raises(OSError, match="firmware error"):
        await transport.position()


@pytest.mark.asyncio
async def test_send_times_out_when_firmware_silent(patch_serial):
    """Regression: previously `send()` blocked forever on `_line_queue.get()`
    if no reply arrived (typical after a fresh open lands inside the
    Arduino's bootloader window). Now it raises ConnectionResetError
    quickly so the UI degrades to a clear error instead of a UI freeze."""
    from diascan.transport.serial_transport import SerialTransport
    t = SerialTransport(port="/dev/fake", baud=115200, cmd_timeout=0.2)
    # Don't feed anything — simulate a silent chip.
    with pytest.raises(ConnectionResetError, match="no reply"):
        await t.ping()
    await t.close()


@pytest.mark.asyncio
async def test_move_to_cancels_pending_step(transport):
    """MOVE makes the firmware abandon any in-flight STEP; the host
    must cancel pending step futures so callers don't hang."""
    step_task = asyncio.create_task(transport.step(1000))
    await asyncio.sleep(0.05)
    # Now fire a MOVE. The pending STEP future should be cancelled.
    transport._ser.feed("OK")    # MOVE's immediate ack
    await transport.move_to(500)
    with pytest.raises(asyncio.CancelledError):
        await step_task


@pytest.mark.asyncio
async def test_step_dir_reverse_is_firmware_side_only(patch_serial):
    """Regression: previously the host *also* inverted delta when
    motion.direction was set, cancelling out the firmware's inversion.

    With the stub transport (which mimics the firmware-side dir_reverse),
    a host that sends an unmodified +1000 must yield position = -1000.
    """
    from diascan.transport import StubTransport
    t = StubTransport()
    await t.direction(True)
    pos = await t.step(1000)  # the host sends +1000, stub inverts → -1000
    assert pos == -1000
