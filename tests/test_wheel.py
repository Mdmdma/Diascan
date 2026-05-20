"""Regression tests for the jog wheel's coalescing send loop.

The wheel was silently jamming after Auto-detect or Flash firmware
closed the transport mid-flight: ``_flush_wheel`` returned early on
``state.transport is None`` and the ``finally`` block that resets
``_wheel_q["pending"]`` never ran. Pin the fixed behaviour here.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from diascan.db import Parameters
from diascan.transport import StubTransport


@pytest.fixture
def wheel_state(tmp_path: Path, monkeypatch):
    """Install a minimal global state so _flush_wheel can run."""
    params = Parameters(db_path=tmp_path / "wheel.db")
    params.init()
    transport = StubTransport()
    from diascan.web import state as state_mod
    monkeypatch.setattr(state_mod.state, "params", params)
    monkeypatch.setattr(state_mod.state, "transport", transport)
    # Reset the module-level wheel queue between tests.
    from diascan.web.tabs import arduino as arduino_mod
    arduino_mod._wheel_q["pending"] = False
    arduino_mod._wheel_q["next"] = None
    return state_mod.state


@pytest.mark.asyncio
async def test_flush_wheel_resets_pending_when_transport_is_none(
    wheel_state, monkeypatch,
):
    """Regression: if state.transport is None at the start of _flush_wheel,
    pending must still reset to False so the next drag can spawn a new task."""
    from diascan.web import state as state_mod
    from diascan.web.tabs import arduino as arduino_mod

    arduino_mod._wheel_q["pending"] = True
    arduino_mod._wheel_q["next"] = 12_000
    monkeypatch.setattr(state_mod.state, "transport", None)
    await arduino_mod._flush_wheel()
    assert arduino_mod._wheel_q["pending"] is False


@pytest.mark.asyncio
async def test_flush_wheel_resets_pending_on_success(wheel_state):
    from diascan.web.tabs import arduino as arduino_mod

    arduino_mod._wheel_q["pending"] = True
    arduino_mod._wheel_q["next"] = 3_000
    await arduino_mod._flush_wheel()
    assert arduino_mod._wheel_q["pending"] is False
    assert arduino_mod._wheel_q["next"] is None
    # Stub records the MOVE.
    assert wheel_state.transport._pos == 3_000


@pytest.mark.asyncio
async def test_flush_wheel_resets_pending_after_transport_error(
    wheel_state, monkeypatch,
):
    """If the transport raises mid-flush, pending still has to reset."""
    from diascan.web.tabs import arduino as arduino_mod

    async def boom(target: int) -> None:
        raise ConnectionResetError("simulated")

    monkeypatch.setattr(wheel_state.transport, "move_to", boom)
    arduino_mod._wheel_q["pending"] = True
    arduino_mod._wheel_q["next"] = 500
    await arduino_mod._flush_wheel()
    assert arduino_mod._wheel_q["pending"] is False
