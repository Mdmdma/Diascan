from __future__ import annotations

import pytest

from diascan.transport import StubTransport, TransportProtocol, open_transport


@pytest.mark.asyncio
async def test_protocol_conformance() -> None:
    t = StubTransport()
    assert isinstance(t, TransportProtocol)
    assert t.is_stub is True


@pytest.mark.asyncio
async def test_ping() -> None:
    t = StubTransport()
    assert await t.ping() == "OK PONG"


@pytest.mark.asyncio
async def test_enable_disable() -> None:
    t = StubTransport()
    await t.enable(True)
    assert t._enabled is True
    await t.enable(False)
    assert t._enabled is False


@pytest.mark.asyncio
async def test_microstepping_and_direction() -> None:
    t = StubTransport()
    await t.microstepping(8)
    assert t._ms == 8
    await t.direction(True)
    assert t._dir_reverse is True


@pytest.mark.asyncio
async def test_step_advances_position() -> None:
    t = StubTransport()
    pos = await t.step(3000)
    assert pos == 3000
    pos = await t.step(-1000)
    assert pos == 2000


@pytest.mark.asyncio
async def test_step_respects_direction_flag() -> None:
    t = StubTransport()
    await t.direction(True)
    await t.step(1000)
    assert await t.position() == -1000


@pytest.mark.asyncio
async def test_zero_resets_position() -> None:
    t = StubTransport()
    await t.step(1234)
    await t.zero()
    assert await t.position() == 0


@pytest.mark.asyncio
async def test_move_to_sets_absolute_position() -> None:
    t = StubTransport()
    await t.step(500)
    await t.move_to(3000)
    assert await t.position() == 3000
    await t.move_to(-1500)
    assert await t.position() == -1500


@pytest.mark.asyncio
async def test_move_to_respects_direction_flag() -> None:
    t = StubTransport()
    await t.direction(True)
    await t.move_to(1000)
    assert await t.position() == -1000


@pytest.mark.asyncio
async def test_set_speed_and_acceleration_live_vs_idle() -> None:
    t = StubTransport()
    await t.set_speed(1500, live=False)
    assert t._max_speed == 1500
    await t.set_speed(800, live=True)
    assert t._max_speed == 800
    await t.set_acceleration(2000, live=True)
    assert t._accel == 2000


@pytest.mark.asyncio
async def test_send_passthrough_for_renderer_push_cmds() -> None:
    t = StubTransport()
    assert await t.send("RT_SPD 999") == "OK"
    assert t._max_speed == 999
    assert await t.send("MS 4") == "OK"
    assert t._ms == 4
    assert await t.send("EN 1") == "OK"
    assert t._enabled is True


def test_open_transport_returns_stub_for_empty_port() -> None:
    t = open_transport(None)
    assert isinstance(t, StubTransport)


def test_open_transport_returns_stub_for_bad_port() -> None:
    # A path that exists but is not a serial device → SerialException → stub.
    t = open_transport("/dev/null")
    assert isinstance(t, StubTransport)


# ----------------------------------------------------------------- UART mode

@pytest.mark.asyncio
async def test_uart_default_off_and_toggles() -> None:
    t = StubTransport()
    assert await t.uart_status() == 0
    await t.uart_mode(True)
    assert await t.uart_status() == 1
    await t.uart_mode(False)
    assert await t.uart_status() == 0


@pytest.mark.asyncio
async def test_uart_only_commands_error_off() -> None:
    t = StubTransport()
    assert (await t.send("CUR 800")).startswith("ERR")
    assert (await t.send("IHOLD 30")).startswith("ERR")
    assert (await t.send("STEALTH 1")).startswith("ERR")
    assert (await t.send("DRV?")).startswith("ERR")


@pytest.mark.asyncio
async def test_uart_current_idle_stealth_round_trip() -> None:
    t = StubTransport()
    await t.uart_mode(True)
    await t.set_current(900)
    assert t._rms_current == 900
    await t.set_idle_current_pct(30)
    assert t._idle_pct == 30
    await t.set_idle_current_pct(150)  # clamped
    assert t._idle_pct == 100
    await t.stealthchop(False)
    assert t._stealth is False


@pytest.mark.asyncio
async def test_driver_status_returns_hex_int_in_uart_mode() -> None:
    t = StubTransport()
    await t.uart_mode(True)
    assert await t.driver_status() == 0
